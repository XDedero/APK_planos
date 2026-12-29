"""Repair assignments, independent review decisions and completed defect history."""
from datetime import date

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Prefetch, Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .accounts import is_primary_administrator
from .authorization import is_administrator, visible_plans
from .company_brand import brand_context
from .device_push import push_worker_wakeup, reset_push
from .maintenance_alerts import account_name, touch_inboxes
from .maintenance_assignments import repair_reviewers
from .maintenance_reports import button_users, confirm_button_maintenance, published_button
from .maintenance_storage import EvidenceDrive, EvidenceUnavailable, prepared_images
from .models import (DefectRepair, LatestMaintenance, MaintenanceNotification, MaintenancePartUsage,
                     Motor, PdfMarker, PdfPlan, Plan, RepairEvidence, ResolvedDefect)
from .pwa import asset_version
from .repair_evidence import release_evidence, stage_evidence
from .spare_parts import (apply_maintenance_parts, confirm_maintenance_parts, parse_parts_payload,
                          restore_maintenance_parts, usage_summary_rows, validate_parts_availability)
from .tenant_runtime import workspace


def text_field(data, name, limit, required=True):
    value = data.get(name, '').strip()
    if required and not value:
        raise ValidationError('Completa el título y la descripción de cada trabajo informado.')
    if len(value) > limit:
        raise ValidationError(f'El campo supera el máximo de {limit} caracteres.')
    return value


def user_allowed(user):
    if not user.is_authenticated or not user.is_active:
        raise PermissionDenied


def current_attempt(request, task, status):
    if task.status != status or request.POST.get('attempt') != str(task.attempt):
        raise ValidationError('Esta solicitud cambió. Revisa la versión actual en tu buzón.')


def update_notice(task, message, *, extra_recipients=()):
    notices = task.notices.filter(kind=MaintenanceNotification.Kind.REPAIR)
    notices.update(day=timezone.localdate(), message=message, created_at=timezone.now())
    reset_push(notices)
    touch_inboxes({pk for pk in (task.assignee_id, task.assigned_by_id, *extra_recipients) if pk})
    transaction.on_commit(push_worker_wakeup.set)


@require_POST
@never_cache
@transaction.atomic
def confirm_defect_notification(request, notification_id):
    if not is_administrator(request.user):
        raise PermissionDenied
    notice = get_object_or_404(
        MaintenanceNotification.objects.select_for_update(),
        pk=notification_id,
        kind=MaintenanceNotification.Kind.DEFECT,
        button_deleted=False,
    )
    button = published_button(notice.maintenance_key) if notice.maintenance_key else (
        PdfMarker.objects.filter(
            plan__draft_of__isnull=True, plan__name=notice.plan_name, label=notice.button_name,
        ).select_related('plan').first()
        or Motor.objects.filter(
            plan__draft_of__isnull=True, plan__name=notice.plan_name, name=notice.button_name,
        ).select_related('plan').first()
    )
    is_primary = is_primary_administrator(request.user)
    if not is_primary:
        if button is not None:
            if request.user not in button_users(button, sync=True)[1]:
                raise PermissionDenied
        elif notice.recipient_id != request.user.pk:
            raise PermissionDenied
    if not is_primary and button is None:
        siblings = MaintenanceNotification.objects.filter(pk=notice.pk)
    else:
        match_q = Q(pk=notice.pk)
        if notice.maintenance_key and notice.title:
            match_q |= Q(maintenance_key=notice.maintenance_key, title=notice.title)
        match_q |= Q(
            plan_name=notice.plan_name,
            button_name=notice.button_name,
            description=notice.description,
        ) & (Q(message=notice.message) | Q(title='') | Q(maintenance_key__isnull=True))
        siblings = MaintenanceNotification.objects.filter(
            kind=MaintenanceNotification.Kind.DEFECT,
            button_deleted=False,
        ).filter(match_q)
    affected = set(siblings.values_list('recipient_id', flat=True))
    siblings.delete()
    touch_inboxes(affected)
    if request.headers.get('Accept') == 'application/json':
        return HttpResponse(status=204)
    messages.success(request, 'Desperfecto confirmado.')
    return redirect('notifications')


@require_POST
@never_cache
def submit_repair(request, repair_id):
    user_allowed(request.user)
    tasks = DefectRepair.objects.filter(pk=repair_id, assignee=request.user)
    staged = []
    try:
        task = get_object_or_404(tasks)
        current_attempt(request, task, DefectRepair.Status.OPEN)
        title = text_field(request.POST, 'title', 120)
        description = text_field(request.POST, 'description', 2000)
        today = timezone.localdate()
        try:
            performed_on = date.fromisoformat(request.POST.get('performed_on') or today.isoformat())
        except ValueError:
            raise ValidationError('Indica una fecha válida para el arreglo.')
        if performed_on > today:
            raise ValidationError('La fecha del arreglo no puede ser futura.')
        repair_files = request.FILES.getlist('images')
        if len(repair_files) > 1:
            raise ValidationError('Adjunta hasta una imagen del arreglo.')
        images = [(False, photo) for photo in prepared_images(repair_files)]
        full = bool(request.POST.get('full_maintenance'))
        if full:
            if task.maintenance_result == 'accepted':
                raise ValidationError('La mantención de esta solicitud ya fue aprobada.')
            maintenance_title = text_field(request.POST, 'maintenance_title', 120)
            maintenance_description = text_field(request.POST, 'maintenance_description', 2000)
            images.extend((True, photo) for photo in prepared_images(request.FILES.getlist('maintenance_images')))
        used_parts = parse_parts_payload(request.POST.get('used_parts'))
        validate_parts_availability(used_parts)
        staged = stage_evidence(images)
        with transaction.atomic():
            task = get_object_or_404(tasks.select_for_update())
            current_attempt(request, task, DefectRepair.Status.OPEN)
            button = published_button(task.maintenance_key)
            reviewers = repair_reviewers(task, button=button)
            if not reviewers:
                raise ValidationError('No hay un administrador supervisor disponible para revisar este arreglo.')
            task.title, task.description = title, description
            if full:
                task.maintenance_title, task.maintenance_description = maintenance_title, maintenance_description
                task.maintenance_result = 'pending'
            task.attempt += 1
            task.performed_on = performed_on
            task.status = DefectRepair.Status.REVIEW
            task.save()
            if used_parts:
                apply_maintenance_parts(
                    used_parts,
                    actor=request.user,
                    repair=task,
                    maintenance_key=task.maintenance_key,
                    note=f'Arreglo {task.piece}: {task.button_name}',
                )
            attached = RepairEvidence.objects.filter(pk__in=staged, repair=None).update(repair=task)
            if attached != len(staged):
                raise ValidationError('Las imágenes caducaron. Vuelve a enviar el reporte.')
            task.notices.filter(kind=MaintenanceNotification.Kind.INSPECT).delete()
            MaintenanceNotification.objects.bulk_create([
                MaintenanceNotification(
                    repair=task,
                    kind=MaintenanceNotification.Kind.INSPECT,
                    recipient_id=reviewer.pk,
                    responsible_id=task.assignee_id,
                    responsible_name=(task.assignee_name or '')[:301],
                    maintenance_key=task.maintenance_key,
                    day=today,
                    plan_name=(task.plan_name or '')[:255],
                    button_name=(task.button_name or 'Botón')[:255],
                    message=f'{task.assignee_name} solicita validar el arreglo de {task.piece}.',
                )
                for reviewer in reviewers
            ])
            update_notice(
                task,
                f'Arreglo de {task.piece} enviado a revisión.',
                extra_recipients={reviewer.pk for reviewer in reviewers},
            )
    except ValidationError as exc:
        messages.error(request, ' '.join(exc.messages))
    except EvidenceUnavailable as exc:
        messages.error(request, str(exc))
    except IntegrityError:
        messages.error(request, 'No se pudo enviar el reporte del arreglo. Intenta nuevamente.')
    else:
        messages.success(request, 'Reporte de arreglo enviado a los supervisores.')
    finally:
        if staged:
            RepairEvidence.objects.filter(pk__in=staged, repair=None).update(cleanup_after=timezone.now())
    return redirect('notifications')


def detach_defect(task, *, resolved, user=None):
    # A working copy or another local version of the drawing may still be open.
    for model, plan_model in ((Motor, Plan), (PdfMarker, PdfPlan)):
        buttons = model.objects.select_for_update().filter(maintenance_key=task.maintenance_key).order_by('pk')
        touched_plan_ids = set()
        for button in buttons.only('maintenance_defects', 'plan_id'):
            rows = []
            for row in button.maintenance_defects:
                if row.get('repair_id') != str(task.pk):
                    rows.append(row)
                elif not resolved:
                    rows.append({key: value for key, value in row.items() if key != 'repair_id'})
            if rows != button.maintenance_defects:
                button.maintenance_defects = rows
                button.save(update_fields=['maintenance_defects'])
                touched_plan_ids.add(button.plan_id)
        if touched_plan_ids:
            from . import live_plans

            for plan in plan_model.objects.filter(pk__in=touched_plan_ids, draft_of__isnull=True):
                live_plans.changed(plan, user)
    if resolved:
        ResolvedDefect.objects.get_or_create(pk=task.pk)


def decision(data, name):
    value = data.get(name)
    if value not in ('accept', 'reject'):
        raise ValidationError('Elige aprobar o rechazar cada trabajo informado.')
    return value == 'accept'


def can_decline_repair(user, task):
    if (not task or not is_administrator(user) or task.status == DefectRepair.Status.DONE
            or task.assignee_id != user.pk or task.assigned_by_id == user.pk):
        return False
    if (task.assigned_by_id and task.assigned_by is not None
            and is_primary_administrator(task.assigned_by) and not is_primary_administrator(user)):
        return False
    return True


@require_POST
@never_cache
def review_repair(request, repair_id):
    if not is_administrator(request.user):
        raise PermissionDenied
    try:
        with transaction.atomic():
            key = get_object_or_404(DefectRepair.objects.only('maintenance_key'), pk=repair_id).maintenance_key
            button = published_button(key, lock=True)
            task = get_object_or_404(DefectRepair.objects.select_for_update(), pk=repair_id)
            reviewers = repair_reviewers(task, button=button)
            if request.user not in reviewers:
                raise Http404
            current_attempt(request, task, DefectRepair.Status.REVIEW)
            fixed = decision(request.POST, 'repair_decision')
            task.repair_feedback = '' if fixed else text_field(request.POST, 'repair_feedback', 2000, False)
            # Physically consumed parts remain deducted even if repair/maintenance is rejected (1389d97).
            confirm_maintenance_parts(repair=task)
            confirmed_parts = usage_summary_rows(
                task.part_usages.filter(status=MaintenancePartUsage.Status.APPLIED).order_by('pk')
            )
            reviewer_ids = {reviewer.pk for reviewer in reviewers}
            if task.maintenance_result == 'pending':
                maintained = decision(request.POST, 'maintenance_decision')
                task.maintenance_feedback = '' if maintained else text_field(request.POST, 'maintenance_feedback', 2000, False)
                if maintained:
                    if not button:
                        raise ValidationError('El botón ya no está disponible para confirmar su mantención.')
                    performed_on = task.performed_on or timezone.localdate()
                    newer = (button.last_maintenance and button.last_maintenance > performed_on
                             or LatestMaintenance.objects.filter(pk=key, performed_on__gt=performed_on).exists())
                    if not newer:
                        responsible, supervisors = button_users(button, sync=True)
                        affected = {u.pk for u in (*responsible, *supervisors)} | reviewer_ids
                        affected.update(pk for pk in (task.assignee_id, task.assigned_by_id) if pk)
                        confirm_button_maintenance(button, performed_on, task.maintenance_title,
                                                   task.maintenance_description, task.assignee_id, task.assignee_name,
                                                   task.button_name, affected, used_parts=confirmed_parts)
                        touch_inboxes(affected)
                        if not button.plan.draft_of_id:
                            from . import live_plans

                            live_plans.changed(button.plan, request.user)
                task.maintenance_result = 'accepted' if maintained else 'rejected'
            task.status = DefectRepair.Status.DONE if fixed else DefectRepair.Status.OPEN
            if fixed:
                detach_defect(task, resolved=True, user=request.user)
            task.save()
            release_evidence(task)
            inspect_recipients = set(
                task.notices.filter(kind=MaintenanceNotification.Kind.INSPECT).values_list('recipient_id', flat=True)
            )
            task.notices.filter(kind=MaintenanceNotification.Kind.INSPECT).delete()
            if fixed:
                task.notices.filter(kind=MaintenanceNotification.Kind.REPAIR).delete()
                defect_filter = Q(
                    plan_name=task.plan_name,
                    button_name=task.button_name,
                    message__contains=f'· {task.piece} ·',
                )
                if task.maintenance_key:
                    defect_filter = Q(maintenance_key=task.maintenance_key, title=task.piece[:120]) | defect_filter
                defect_qs = MaintenanceNotification.objects.filter(
                    kind=MaintenanceNotification.Kind.DEFECT,
                    button_deleted=False,
                ).filter(defect_filter)
                defect_recipients = set(defect_qs.values_list('recipient_id', flat=True))
                defect_qs.delete()
                if task.assignee_id:
                    MaintenanceNotification.objects.create(
                        kind=MaintenanceNotification.Kind.GENERAL,
                        recipient_id=task.assignee_id,
                        maintenance_key=task.maintenance_key,
                        plan_name=task.plan_name,
                        button_name=task.button_name,
                        day=timezone.localdate(),
                        sender_name=account_name(request.user),
                        title='Arreglo confirmado',
                        message=f'Arreglo de {task.piece} confirmado por {account_name(request.user)}.',
                    )
                touch_inboxes({
                    pk for pk in (
                        task.assignee_id, task.assigned_by_id,
                        *inspect_recipients, *reviewer_ids, *defect_recipients,
                    ) if pk
                })
                transaction.on_commit(push_worker_wakeup.set)
            else:
                update_notice(
                    task,
                    f'Arreglo de {task.piece} rechazado por {account_name(request.user)}.',
                    extra_recipients=inspect_recipients | reviewer_ids,
                )
    except ValidationError as exc:
        messages.error(request, ' '.join(exc.messages))
    except IntegrityError:
        messages.error(request, 'No se pudo registrar la revisión del arreglo. Intenta nuevamente.')
    else:
        messages.success(request, 'Arreglo confirmado.' if fixed else 'Arreglo rechazado.')
    return redirect('notifications')


@require_POST
@never_cache
@transaction.atomic
def decline_repair(request, repair_id):
    if not is_administrator(request.user):
        raise PermissionDenied
    tasks = DefectRepair.objects.filter(assignee=request.user, pk=repair_id).exclude(
        assigned_by=request.user).exclude(status=DefectRepair.Status.DONE)
    key = get_object_or_404(tasks.only('maintenance_key')).maintenance_key
    published_button(key, lock=True)
    task = get_object_or_404(
        tasks.select_related('assigned_by', 'assigned_by__app_profile').select_for_update(of=('self',))
    )
    if not can_decline_repair(request.user, task):
        raise PermissionDenied
    inspect_recipients = set(
        task.notices.filter(kind=MaintenanceNotification.Kind.INSPECT).values_list('recipient_id', flat=True)
    )
    restore_maintenance_parts(repair=task, actor=request.user, note=f'Arreglo declinado: {task.piece}')
    detach_defect(task, resolved=False, user=request.user)
    release_evidence(task)
    if task.assigned_by_id:
        MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.GENERAL,
            recipient_id=task.assigned_by_id,
            maintenance_key=task.maintenance_key,
            plan_name=task.plan_name,
            button_name=task.button_name,
            day=timezone.localdate(),
            sender_name=task.assignee_name,
            title='Solicitud de arreglo eliminada',
            message=f'{task.assignee_name} declinó el arreglo de {task.piece} en {task.button_name} del plano {task.plan_name}.',
        )
    touch_inboxes({pk for pk in (task.assignee_id, task.assigned_by_id, *inspect_recipients) if pk})
    task.delete()
    transaction.on_commit(push_worker_wakeup.set)
    return redirect('notifications')


@require_GET
@never_cache
def repair_image(request, photo_id):
    user_allowed(request.user)
    photo = get_object_or_404(
        RepairEvidence.objects.select_related('repair'),
        pk=photo_id,
        repair__status=DefectRepair.Status.REVIEW,
    )
    task = photo.repair
    if task.assignee_id != request.user.pk:
        if not is_administrator(request.user):
            raise Http404
        if request.user not in repair_reviewers(task, button=published_button(task.maintenance_key)):
            raise Http404
    try:
        content = EvidenceDrive().download(photo.drive_id)
    except EvidenceUnavailable:
        return HttpResponse('No se pudo cargar la imagen. Intenta nuevamente.', status=503)
    response = HttpResponse(content, content_type='image/jpeg')
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@require_GET
@never_cache
def repair_history(request):
    user_allowed(request.user)
    admin = is_administrator(request.user)
    tasks = DefectRepair.objects.filter(status=DefectRepair.Status.DONE).prefetch_related(
        Prefetch('part_usages',
                 queryset=MaintenancePartUsage.objects.filter(status=MaintenancePartUsage.Status.APPLIED),
                 to_attr='applied_parts'),
    )
    if not admin:
        accessible = Q(assignee=request.user)
        for model in (Plan, PdfPlan):
            accessible |= Q(plan_key__in=visible_plans(request.user, model.objects.all()).values('cloud_key'))
        tasks = tasks.filter(accessible)
    company = workspace.get()
    return render(request, 'mobileApp/repair_history.html', {
        'page': Paginator(tasks.order_by('-performed_on', 'pk'), 30).get_page(request.GET.get('page')),
        'admin': admin, 'asset_version': asset_version(), **(company.brand if company else brand_context()),
    })


@require_POST
@never_cache
@transaction.atomic
def delete_repair_history(request, repair_id):
    if not is_administrator(request.user):
        raise PermissionDenied
    if request.POST.get('confirm') != 'yes':
        return HttpResponse('Confirma la eliminación permanente.', status=400)
    task = get_object_or_404(DefectRepair.objects.select_for_update(), pk=repair_id, status=DefectRepair.Status.DONE)
    touch_inboxes({pk for pk in (task.assignee_id, task.assigned_by_id) if pk})
    task.delete()
    return redirect('repair_history')
