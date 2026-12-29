from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.models import Count, Max, Prefetch, Q
from django.http import HttpResponse, HttpResponseForbidden, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .accounts import is_primary_administrator
from .authorization import is_administrator
from .company_brand import brand_context
from .device_push import push_worker_wakeup
from .maintenance_alerts import (
    ACTION_KINDS, account_name, current_buttons, generate_alerts, prune_expired_notifications, touch_inboxes,
)
from .maintenance_assignments import can_report, eligible_users, repair_reviewers, roles_for_button
from .maintenance_reports import (
    OPEN_STATUSES, button_users, cleanup_report, matches_cycle, published_button, reserve_report,
    review_report, upload_evidence,
)
from .maintenance_storage import EvidenceDrive, EvidenceUnavailable, prepared_images
from .models import (
    DefectRepair, LatestMaintenance, MaintenanceInboxState, MaintenanceNotification,
    MaintenancePartUsage, MaintenanceSubmission, Motor, PdfMarker, RepairEvidence,
)
from .pwa import asset_version
from .repair_views import can_decline_repair
from .spare_parts import parse_parts_payload, validate_parts_availability
from .tenant_runtime import offline_user_id, workspace


def inbox_revision(user):
    revision = MaintenanceInboxState.objects.filter(pk=user.pk).values_list('revision', flat=True).first()
    company = workspace.get()
    admin = is_administrator(user)
    roles = f'{int(can_report(user))}{int(admin)}'
    stats = MaintenanceNotification.objects.filter(
        MaintenanceNotification.inbox_visibility(), recipient=user,
    ).exclude(kind=MaintenanceNotification.Kind.UPDATE).aggregate(
        total=Count('pk'), latest_id=Max('pk'), latest_at=Max('created_at'),
    )
    latest_ts = stats['latest_at'].isoformat() if stats['latest_at'] else ''
    pending_sig = ''
    if admin or can_report(user):
        sub_stats = MaintenanceSubmission.objects.filter(
            status=MaintenanceSubmission.Status.PENDING,
        ).aggregate(total=Count('pk'), latest_id=Max('pk'), latest_at=Max('created_at'))
        sub_ts = sub_stats['latest_at'].isoformat() if sub_stats['latest_at'] else ''
        pending_sig = f'{sub_stats["total"]}:{sub_stats["latest_id"] or ""}:{sub_ts}'
    repair_stats = DefectRepair.objects.filter(
        Q(assignee=user) | Q(notices__recipient=user),
    ).aggregate(
        total=Count('pk', distinct=True),
        max_attempt=Max('attempt'),
        open_count=Count('pk', distinct=True, filter=Q(status=DefectRepair.Status.OPEN)),
        review_count=Count('pk', distinct=True, filter=Q(status=DefectRepair.Status.REVIEW)),
        done_count=Count('pk', distinct=True, filter=Q(status=DefectRepair.Status.DONE)),
    )
    repair_sig = (
        f'{repair_stats["total"]}:{repair_stats["max_attempt"] or ""}:'
        f'{repair_stats["open_count"]}:{repair_stats["review_count"]}:{repair_stats["done_count"]}'
    )
    return (
        f'{company.company_id if company else "main"}:{user.pk}:{roles}:'
        f'{revision or ""}:{timezone.localdate()}:'
        f'{stats["total"]}:{stats["latest_id"] or ""}:{latest_ts}:{pending_sig}:{repair_sig}'
    )


def _prune_safely(user):
    try:
        prune_expired_notifications(recipient=user)
    except OperationalError as exc:
        if connection.vendor != 'sqlite' or 'locked' not in str(exc).lower():
            raise


def _generate_alerts_safely(user):
    try:
        generate_alerts(recipient=user)
    except OperationalError as exc:
        # SQLite can have a concurrent writer when the local worker just started.
        if connection.vendor != 'sqlite' or 'locked' not in str(exc).lower():
            raise


@require_GET
@never_cache
def notification_changes(request):
    if not request.user.is_authenticated or not request.user.is_active:
        return HttpResponse(status=401)
    _prune_safely(request.user)
    _generate_alerts_safely(request.user)
    return JsonResponse({'changed': request.GET.get('revision') != inbox_revision(request.user)})


@require_GET
@never_cache
def notifications(request):
    partial = request.GET.get('partial') == '1'
    if not request.user.is_authenticated or not request.user.is_active:
        if partial:
            return HttpResponse(status=401)
        return redirect('index')
    admin = is_administrator(request.user)
    _prune_safely(request.user)
    _generate_alerts_safely(request.user)
    revision = inbox_revision(request.user)
    items = MaintenanceNotification.objects.filter(MaintenanceNotification.inbox_visibility(), recipient=request.user)
    # The pending review cards below render these notices together with their evidence and actions.
    items = items.exclude(kind__in=(MaintenanceNotification.Kind.REVIEW, MaintenanceNotification.Kind.UPDATE)).select_related(
        'repair', 'repair__assigned_by', 'repair__assigned_by__app_profile', 'spare_part', 'spare_part__category',
    ).prefetch_related(
        Prefetch('repair__photos', queryset=RepairEvidence.objects.only('id', 'repair_id', 'maintenance'), to_attr='evidence'),
        Prefetch('repair__part_usages',
                 queryset=MaintenancePartUsage.objects.exclude(status=MaintenancePartUsage.Status.RESTORED),
                 to_attr='active_parts'),
    )
    open_reports = MaintenanceSubmission.objects.filter(status__in=OPEN_STATUSES)
    page = Paginator(items, 25).get_page(request.GET.get('page'))
    own_notices = ([item for item in page if item.kind in ACTION_KINDS and not item.button_deleted]
                   if can_report(request.user) else [])
    own_keys = {item.maintenance_key for item in own_notices if item.maintenance_key}
    confirmed_keys = {item.maintenance_key for item in page if item.kind == 'confirmed' and item.maintenance_key}
    latest = LatestMaintenance.objects.in_bulk(confirmed_keys) if confirmed_keys else {}
    for item in page:
        item.latest = latest.get(item.maintenance_key)
    pending = open_reports.filter(status=MaintenanceSubmission.Status.PENDING)
    review_keys = {key for key in pending.values_list('maintenance_key', flat=True) if key} if admin else set()
    repair_keys = {
        item.repair.maintenance_key for item in page
        if item.repair_id and item.repair.status == DefectRepair.Status.OPEN and item.repair.maintenance_key
    }
    inspect_repair_keys = {
        item.repair.maintenance_key for item in page
        if admin and item.repair_id and item.kind == MaintenanceNotification.Kind.INSPECT
        and item.repair.status == DefectRepair.Status.REVIEW and item.repair.maintenance_key
    }
    defect_keys = {
        item.maintenance_key for item in page
        if admin and item.kind == MaintenanceNotification.Kind.DEFECT
        and not item.button_deleted and item.maintenance_key
    }
    users = (eligible_users(sync=bool(workspace.get()))
             if (own_keys or review_keys or inspect_repair_keys or defect_keys) else [])
    buttons, authorized_keys = {}, set()
    query_keys = own_keys | review_keys | inspect_repair_keys | defect_keys
    button_categories = {}
    for model in (Motor, PdfMarker):
        candidates = (current_buttons(model).filter(maintenance_key__in=query_keys).select_related('plan', 'category')
                      if query_keys else current_buttons(model).none())
        for button in candidates:
            responsible, supervisors = roles_for_button(button, users)
            buttons[button.maintenance_key] = (button, responsible, supervisors)
            if button.category_id:
                button_categories[button.maintenance_key] = (str(button.category_id), button.category.name)
            if request.user in supervisors:
                authorized_keys.add(button.maintenance_key)
    extra_repair_keys = repair_keys - set(button_categories)
    if extra_repair_keys:
        for model in (Motor, PdfMarker):
            for button in current_buttons(model).filter(
                maintenance_key__in=extra_repair_keys, category__isnull=False,
            ).select_related('category'):
                button_categories.setdefault(button.maintenance_key, (str(button.category_id), button.category.name))
    waiting = set(open_reports.filter(maintenance_key__in=own_keys).values_list('maintenance_key', flat=True)) if own_keys else set()
    for item in own_notices:
        button, responsible, supervisors = buttons.get(item.maintenance_key, (None, [], []))
        cat_id, cat_name = button_categories.get(item.maintenance_key, ('', item.category_name))
        item.button_category_id = cat_id
        item.button_category_name = cat_name
        if request.user in responsible and matches_cycle(button, item):
            item.awaiting_review = item.maintenance_key in waiting
            item.can_submit = bool(supervisors)
            item.needs_supervisor = not supervisors
    for item in page:
        if item.repair_id:
            item.can_decline_repair = can_decline_repair(request.user, item.repair)
        if item.repair_id and item.repair.status == DefectRepair.Status.OPEN:
            cat_id, cat_name = button_categories.get(item.repair.maintenance_key, ('', ''))
            item.button_category_id = cat_id
            item.button_category_name = cat_name
        if item.repair_id and item.kind == MaintenanceNotification.Kind.INSPECT:
            button = buttons.get(item.repair.maintenance_key, (None, [], []))[0]
            item.can_review_repair = bool(
                admin and item.repair.status == DefectRepair.Status.REVIEW
                and request.user in repair_reviewers(item.repair, button=button, users=users)
            )
        if item.repair_id and hasattr(item.repair, 'evidence'):
            item.repair.repair_photos = [p for p in item.repair.evidence if not p.maintenance]
            item.repair.maintenance_photos = [p for p in item.repair.evidence if p.maintenance]
        if item.kind == MaintenanceNotification.Kind.DEFECT and not item.button_deleted:
            item.can_confirm_defect = bool(
                is_primary_administrator(request.user)
                or (admin and (item.maintenance_key in authorized_keys or item.maintenance_key not in buttons))
            )
            item.dismissible = not item.can_confirm_defect
        else:
            item.dismissible = item.can_dismiss
    review_page = None
    if admin:
        pending = pending.filter(maintenance_key__in=authorized_keys).prefetch_related(
            Prefetch('part_usages',
                     queryset=MaintenancePartUsage.objects.exclude(status=MaintenancePartUsage.Status.RESTORED),
                     to_attr='active_parts'),
        ).order_by('created_at', 'pk')
        review_page = Paginator(pending, 25).get_page(request.GET.get('revision'))
    context = {
        'page': page,
        'can_reply': admin, 'inbox_revision': revision,
        'review_page': review_page, 'inbox_user_id': offline_user_id(request),
    }
    if partial:
        return render(request, 'mobileApp/maintenance_inbox_content.html', context)
    company = workspace.get()
    return render(request, 'mobileApp/maintenance_inbox.html', {
        **context, 'asset_version': asset_version(),
        **(company.brand if company else brand_context()),
    })


@require_POST
@never_cache
@transaction.atomic
def reply_to_notification(request, notification_id):
    if not is_administrator(request.user):
        return HttpResponseForbidden('Solo los administradores pueden responder a las alertas de mantención.')
    alert = get_object_or_404(MaintenanceNotification.objects.select_related('responsible').select_for_update(of=('self',)),
                             pk=notification_id, kind=MaintenanceNotification.Kind.ALERT, recipient=request.user,
                             button_deleted=False)
    button = published_button(alert.maintenance_key)
    if button is None or request.user not in button_users(button, sync=True)[1]:
        return HttpResponseForbidden('Solo un supervisor asignado puede responder a esta mantención.')
    message = request.POST.get('message', '').strip()
    if not alert.responsible or not alert.responsible.is_active:
        messages.error(request, 'La cuenta responsable ya no está disponible.')
    elif not 1 <= len(message) <= 2000:
        messages.error(request, 'Escribe un mensaje de entre 1 y 2.000 caracteres.')
    else:
        MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.REPLY, reply_to=alert,
            recipient=alert.responsible, responsible=alert.responsible, responsible_name=alert.responsible_name,
            maintenance_key=alert.maintenance_key, last_maintenance=alert.last_maintenance, due_date=alert.due_date,
            plan_name=alert.plan_name, button_name=alert.button_name, category_name=alert.category_name,
            day=timezone.localdate(), sender_name=account_name(request.user), message=message,
        )
        messages.success(request, f'Mensaje enviado a {alert.responsible_name}.')
        touch_inboxes({alert.responsible_id})
        transaction.on_commit(push_worker_wakeup.set)
    return redirect('notifications')


@require_POST
@never_cache
def submit_maintenance(request, notification_id):
    if not request.user.is_authenticated or not request.user.is_active:
        return HttpResponseForbidden('Inicia sesión para enviar la mantención.')
    notice = get_object_or_404(MaintenanceNotification, pk=notification_id, kind__in=ACTION_KINDS,
                               recipient=request.user, responsible=request.user)
    title = request.POST.get('title', '').strip()
    description = request.POST.get('description', '').strip()
    try:
        if not 1 <= len(title) <= 120:
            raise ValidationError('Ingresa un título de entre 1 y 120 caracteres.')
        if len(description) > 2000:
            raise ValidationError('La descripción puede tener hasta 2.000 caracteres.')
        used_parts = parse_parts_payload(request.POST.get('used_parts'))
        validate_parts_availability(used_parts)
        images = prepared_images(request.FILES.getlist('images'))
        report = reserve_report(request.user, notice, title, description)
        upload_evidence(report, images, used_parts=used_parts, actor=request.user)
    except ValidationError as exc:
        messages.error(request, ' '.join(exc.messages))
    except EvidenceUnavailable as exc:
        messages.error(request, str(exc))
    except IntegrityError:
        messages.error(request, 'Ya existe un reporte en revisión para esta mantención.')
    else:
        messages.success(request, 'Reporte enviado a los supervisores de este botón.')
    return redirect('notifications')


@require_GET
@never_cache
def maintenance_image(request, report_id, image_number):
    if not is_administrator(request.user):
        return HttpResponseForbidden('Solo los administradores pueden ver estas imágenes.')
    report = get_object_or_404(MaintenanceSubmission, pk=report_id, status=MaintenanceSubmission.Status.PENDING)
    button = published_button(report.maintenance_key)
    if button is None or request.user not in button_users(button, sync=True)[1]:
        raise Http404
    if not 1 <= image_number <= len(report.drive_images):
        raise Http404
    try:
        data = EvidenceDrive().download(report.drive_images[image_number - 1])
    except EvidenceUnavailable:
        return HttpResponse('No se pudo cargar la imagen. Intenta nuevamente.', status=503)
    response = HttpResponse(data, content_type='image/jpeg')
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@require_POST
@never_cache
def decide_maintenance(request, report_id):
    if not is_administrator(request.user):
        return HttpResponseForbidden('Solo los administradores pueden revisar la mantención.')
    decision = request.POST.get('decision')
    if decision not in ('accept', 'reject'):
        return HttpResponse('Indica si aceptas o rechazas la mantención.', status=400)
    try:
        report = MaintenanceSubmission.objects.filter(pk=report_id, status=MaintenanceSubmission.Status.PENDING).first()
        if report is None:
            raise ValidationError('Esta mantención ya fue revisada o ya no está disponible.')
        report = review_report(report, request.user, accept=decision == 'accept')
    except ValidationError as exc:
        messages.error(request, ' '.join(exc.messages))
    except IntegrityError:
        messages.error(request, 'No se pudo completar la revisión. Recarga el buzón e intenta nuevamente.')
    else:
        cleanup_report(report)
        messages.success(request, 'Mantención confirmada.' if decision == 'accept' else 'Reporte rechazado.')
    return redirect('notifications')
