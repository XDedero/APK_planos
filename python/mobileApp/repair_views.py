"""Repair assignments, independent review decisions and completed defect history."""
from datetime import date

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .authorization import is_administrator, visible_plans
from .company_brand import brand_context
from .device_push import push_worker_wakeup, reset_push
from .maintenance_alerts import touch_inboxes
from .maintenance_reports import button_users, confirm_button_maintenance, published_button
from .maintenance_storage import EvidenceDrive, EvidenceUnavailable, prepared_images
from .models import (DefectRepair, LatestMaintenance, MaintenanceNotification, Motor, PdfMarker,
                     PdfPlan, Plan, RepairEvidence, ResolvedDefect)
from .pwa import asset_version
from .repair_evidence import release_evidence, stage_evidence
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


def update_notice(task, message):
    notices = task.notices.filter(kind=MaintenanceNotification.Kind.REPAIR)
    notices.update(day=timezone.localdate(), message=message)
    reset_push(notices)
    touch_inboxes({pk for pk in (task.assignee_id, task.assigned_by_id) if pk})
    transaction.on_commit(push_worker_wakeup.set)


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
        staged = stage_evidence(images)
        with transaction.atomic():
            task = get_object_or_404(tasks.select_for_update())
            current_attempt(request, task, DefectRepair.Status.OPEN)
            if not task.assigned_by_id:
                raise ValidationError('La cuenta del administrador que asignó el arreglo ya no está disponible.')
            task.title, task.description = title, description
            if full:
                task.maintenance_title, task.maintenance_description = maintenance_title, maintenance_description
                task.maintenance_result = 'pending'
            task.attempt += 1
            task.performed_on = performed_on
            task.status = DefectRepair.Status.REVIEW
            task.save()
            attached = RepairEvidence.objects.filter(pk__in=staged, repair=None).update(repair=task)
            if attached != len(staged):
                raise ValidationError('Las imágenes caducaron. Vuelve a enviar el reporte.')
            task.notices.create(kind=MaintenanceNotification.Kind.INSPECT, recipient_id=task.assigned_by_id,
                                day=today, plan_name=task.plan_name, button_name=task.button_name,
                                message=f'{task.assignee_name} solicita validar el arreglo de {task.piece}.')
            update_notice(task, f'Arreglo de {task.piece} enviado a revisión.')
    except ValidationError as exc:
        messages.error(request, ' '.join(exc.messages))
    except EvidenceUnavailable as exc:
        messages.error(request, str(exc))
    finally:
        if staged:
            RepairEvidence.objects.filter(pk__in=staged, repair=None).update(cleanup_after=timezone.now())
    return redirect('notifications')


def detach_defect(task, *, resolved):
    # A working copy or another local version of the drawing may still be open.
    for model in (Motor, PdfMarker):
        buttons = model.objects.select_for_update().filter(maintenance_key=task.maintenance_key).order_by('pk')
        for button in buttons.only('maintenance_defects'):
            rows = []
            for row in button.maintenance_defects:
                if row.get('repair_id') != str(task.pk):
                    rows.append(row)
                elif not resolved:
                    rows.append({key: value for key, value in row.items() if key != 'repair_id'})
            if rows != button.maintenance_defects:
                button.maintenance_defects = rows
                button.save(update_fields=['maintenance_defects'])
    if resolved:
        ResolvedDefect.objects.get_or_create(pk=task.pk)


def decision(data, name):
    value = data.get(name)
    if value not in ('accept', 'reject'):
        raise ValidationError('Elige aprobar o rechazar cada trabajo informado.')
    return value == 'accept'


@require_POST
@never_cache
def review_repair(request, repair_id):
    if not is_administrator(request.user):
        raise PermissionDenied
    try:
        with transaction.atomic():
            tasks = DefectRepair.objects.filter(pk=repair_id, assigned_by=request.user)
            key = get_object_or_404(tasks.only('maintenance_key')).maintenance_key
            button = published_button(key, lock=True)
            task = get_object_or_404(tasks.select_for_update())
            current_attempt(request, task, DefectRepair.Status.REVIEW)
            fixed = decision(request.POST, 'repair_decision')
            task.repair_feedback = '' if fixed else text_field(request.POST, 'repair_feedback', 2000, False)
            if task.maintenance_result == 'pending':
                maintained = decision(request.POST, 'maintenance_decision')
                task.maintenance_feedback = '' if maintained else text_field(request.POST, 'maintenance_feedback', 2000, False)
                if maintained:
                    if not button:
                        raise ValidationError('El botón ya no está disponible para confirmar su mantención.')
                    newer = (button.last_maintenance and button.last_maintenance > task.performed_on
                             or LatestMaintenance.objects.filter(pk=key, performed_on__gt=task.performed_on).exists())
                    if not newer:
                        responsible, supervisors = button_users(button)
                        affected = {u.pk for u in (*responsible, *supervisors)}
                        affected.update(pk for pk in (task.assignee_id, task.assigned_by_id) if pk)
                        confirm_button_maintenance(button, task.performed_on, task.maintenance_title,
                                                   task.maintenance_description, task.assignee_id, task.assignee_name,
                                                   task.button_name, affected)
                        touch_inboxes(affected)
                task.maintenance_result = 'accepted' if maintained else 'rejected'
            task.status = DefectRepair.Status.DONE if fixed else DefectRepair.Status.OPEN
            if fixed:
                detach_defect(task, resolved=True)
            task.save()
            release_evidence(task)
            task.notices.filter(kind=MaintenanceNotification.Kind.INSPECT).delete()
            outcome = 'confirmado' if fixed else 'rechazado'
            update_notice(task, f'Arreglo de {task.piece} {outcome} por {task.assigner_name}.')
    except ValidationError as exc:
        messages.error(request, ' '.join(exc.messages))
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
    task = get_object_or_404(tasks.select_for_update())
    detach_defect(task, resolved=False)
    release_evidence(task)
    if task.assigned_by_id:
        MaintenanceNotification.objects.create(kind=MaintenanceNotification.Kind.GENERAL, recipient_id=task.assigned_by_id,
            day=timezone.localdate(), sender_name=task.assignee_name, title='Solicitud de arreglo eliminada',
            message=f'{task.assignee_name} declinó el arreglo de {task.piece} en {task.button_name} del plano {task.plan_name}.')
    touch_inboxes({pk for pk in (task.assignee_id, task.assigned_by_id) if pk})
    task.delete()
    transaction.on_commit(push_worker_wakeup.set)
    return redirect('notifications')


@require_GET
@never_cache
def repair_image(request, photo_id):
    user_allowed(request.user)
    allowed = Q(repair__assignee=request.user)
    if is_administrator(request.user):
        allowed |= Q(repair__assigned_by=request.user)
    photo = get_object_or_404(RepairEvidence.objects.filter(allowed), pk=photo_id, repair__status=DefectRepair.Status.REVIEW)
    try:
        content = EvidenceDrive().download(photo.drive_id)
    except EvidenceUnavailable:
        return HttpResponse('No se pudo cargar la imagen. Intenta nuevamente.', status=503)
    return HttpResponse(content, content_type='image/jpeg')


@require_GET
@never_cache
def repair_history(request):
    user_allowed(request.user)
    admin = is_administrator(request.user)
    tasks = DefectRepair.objects.filter(status=DefectRepair.Status.DONE)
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
