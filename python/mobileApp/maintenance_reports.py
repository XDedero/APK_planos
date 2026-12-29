"""Submission and review of maintenance work against a published button."""
from datetime import timedelta
import logging

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from .device_push import push_worker_wakeup, reset_push
from .maintenance import next_date
from .maintenance_alerts import ACTION_KINDS, account_name, current_buttons, record_notifications, touch_inboxes
from .maintenance_assignments import eligible_users, roles_for_button
from .maintenance_storage import EvidenceDrive, EvidenceUnavailable, InvalidEvidenceId
from .models import LatestMaintenance, MaintenanceNotification, MaintenanceSubmission, Motor, PdfMarker
from .spare_parts import apply_maintenance_parts, confirm_maintenance_parts, restore_maintenance_parts


OPEN_STATUSES = (MaintenanceSubmission.Status.UPLOADING, MaintenanceSubmission.Status.PENDING)
logger = logging.getLogger(__name__)


def published_button(key, *, lock=False):
    for model in (PdfMarker, Motor):
        buttons = current_buttons(model).filter(maintenance_key=key)
        if lock:
            buttons = buttons.select_for_update(of=('self',))
        button = buttons.first()
        if button is not None:
            return button
    return None


def matches_cycle(button, notice):
    return bool(button and button.last_maintenance is not None and button.next_maintenance is not None
                and button.last_maintenance == notice.last_maintenance
                and button.next_maintenance == notice.due_date)


def button_users(button, *, sync=False):
    return roles_for_button(button, eligible_users(sync=sync))


@transaction.atomic
def reserve_report(user, notice, title, description, used_parts=None):
    button = published_button(notice.maintenance_key, lock=True)
    if notice.button_deleted or notice.recipient_id != user.pk or notice.responsible_id != user.pk:
        raise PermissionDenied
    if not matches_cycle(button, notice) or notice.last_maintenance is None or notice.due_date is None:
        raise ValidationError('La programación cambió. Revisa el aviso actualizado en tu buzón.')
    responsible, supervisors = button_users(button, sync=True)
    if user not in responsible:
        raise PermissionDenied
    if not supervisors:
        raise ValidationError('La mantención necesita un supervisor. Pide a un administrador que lo asigne.')
    if MaintenanceSubmission.objects.filter(maintenance_key=notice.maintenance_key, status__in=OPEN_STATUSES).exists():
        raise ValidationError('Ya hay un reporte de esta mantención en revisión.')
    try:
        with transaction.atomic():
            report = MaintenanceSubmission.objects.create(
                maintenance_key=notice.maintenance_key, submitted_by=user,
                status=MaintenanceSubmission.Status.UPLOADING,
                title=title, description=description, last_maintenance=notice.last_maintenance,
                due_date=notice.due_date, plan_name=(notice.plan_name or '')[:255],
                button_name=(notice.button_name or 'Botón')[:255],
                responsible_name=(notice.responsible_name or '')[:301],
            )
    except IntegrityError as exc:
        raise ValidationError('Ya hay un reporte de esta mantención en revisión.') from exc
    if used_parts:
        apply_maintenance_parts(
            used_parts,
            actor=user,
            submission=report,
            maintenance_key=notice.maintenance_key,
            note=f'Mantención: {notice.button_name} ({notice.plan_name})',
        )
    return report


@transaction.atomic
def mark_for_cleanup(report, *, actor=None, restore_parts=True):
    if restore_parts:
        restore_maintenance_parts(
            submission=report,
            actor=actor,
            note=f'Devolución de mantención: {report.button_name or ""}'.strip(),
        )
    MaintenanceNotification.objects.filter(review_report=report).delete()
    MaintenanceSubmission.objects.filter(pk=report.pk).update(
        status=MaintenanceSubmission.Status.CLEANUP, submitted_by=None,
        title='', description='', plan_name='', button_name='', responsible_name='',
    )


def cleanup_report(report, drive=None):
    try:
        if report.drive_images:
            drive = drive or EvidenceDrive()
            for file_id in report.drive_images:
                try:
                    drive.delete(file_id)
                except InvalidEvidenceId:
                    logger.warning('Se omitió una referencia inválida de evidencia de mantención.')
    except EvidenceUnavailable:
        logger.warning('Se reintentará retirar evidencia temporal de mantención en Drive.')
        return
    MaintenanceSubmission.objects.filter(pk=report.pk, status=MaintenanceSubmission.Status.CLEANUP).delete()


def sync_review_notices(report, supervisors):
    recipients = {user.pk for user in supervisors if user.pk}
    notices = MaintenanceNotification.objects.filter(review_report=report)
    previous = set(notices.values_list('recipient_id', flat=True))
    if previous - recipients:
        notices.filter(recipient_id__in=previous - recipients).delete()
    missing = recipients - previous
    if missing:
        day = timezone.localdate(report.created_at) if report.created_at else timezone.localdate()
        plan_name = (report.plan_name or '')[:255]
        button_label = (report.button_name or 'Botón')[:255]
        responsible_name = (report.responsible_name or '')[:301]
        MaintenanceNotification.objects.bulk_create([
            MaintenanceNotification(
                kind=MaintenanceNotification.Kind.REVIEW, maintenance_key=report.maintenance_key, recipient_id=recipient,
                review_report=report,
                responsible_id=report.submitted_by_id, responsible_name=responsible_name,
                last_maintenance=report.last_maintenance, due_date=report.due_date,
                plan_name=plan_name, button_name=button_label, day=day,
                message=(f'{button_label} · Plano {plan_name}. '
                         f'Revisa el reporte de {responsible_name} en tu buzón.'),
            ) for recipient in sorted(missing)
        ], ignore_conflicts=True)
        transaction.on_commit(push_worker_wakeup.set)
    return previous | recipients


def restore_pending_review_notices():
    notices = MaintenanceNotification.objects.filter(review_report_id=OuterRef('pk'))
    pending = MaintenanceSubmission.objects.filter(status=MaintenanceSubmission.Status.PENDING)
    for report_id, key in pending.filter(~Exists(notices)).values_list('pk', 'maintenance_key'):
        with transaction.atomic():
            button = published_button(key, lock=True)
            report = pending.select_for_update().filter(pk=report_id).first()
            if button and report:
                touch_inboxes(sync_review_notices(report, button_users(button, sync=True)[1]))


def upload_evidence(report, images, *, used_parts=None, actor=None):
    drive = None
    try:
        if images:
            drive = EvidenceDrive()
            report.drive_images = drive.reserve(len(images))
            if not MaintenanceSubmission.objects.filter(pk=report.pk, status=report.Status.UPLOADING).update(
                    drive_images=report.drive_images):
                raise ValidationError('El botón cambió antes de enviar el reporte.')
            # Upload outside the database transaction so Drive I/O never holds Postgres row locks.
            for file_id, photo in zip(report.drive_images, images, strict=True):
                drive.upload(file_id, photo)
        with transaction.atomic():
            submission = MaintenanceSubmission.objects.select_for_update().filter(
                pk=report.pk, status=report.Status.UPLOADING,
            ).first()
            if not submission:
                raise ValidationError('El botón cambió antes de enviar el reporte.')
            if used_parts:
                apply_maintenance_parts(
                    used_parts,
                    actor=actor or submission.submitted_by,
                    submission=submission,
                    maintenance_key=submission.maintenance_key,
                    note=f'Mantención: {submission.button_name} ({submission.plan_name})',
                )
            MaintenanceSubmission.objects.filter(
                pk=submission.pk, status=report.Status.UPLOADING,
            ).update(status=report.Status.PENDING)
            button = published_button(report.maintenance_key)
            if button:
                responsible, supervisors = button_users(button, sync=True)
                touch_inboxes(sync_review_notices(report, supervisors) | {user.pk for user in responsible})
    except ValidationError:
        mark_for_cleanup(report)
        raise
    except EvidenceUnavailable:
        mark_for_cleanup(report)
        cleanup_report(report, drive)
        raise
    except Exception:
        try:
            mark_for_cleanup(report)
        except Exception:
            logger.exception('No se pudo limpiar la reserva fallida de mantención %s.', report.pk)
        raise


def confirm_button_maintenance(button, performed_on, title, description, worker_id, worker_name, name, affected, used_parts=None):
    next_due = (next_date(performed_on, button.maintenance_interval, button.maintenance_unit)
                if button.maintenance_interval else None)
    LatestMaintenance.objects.update_or_create(
        maintenance_key=button.maintenance_key,
        defaults=dict(
            title=(title or '')[:120],
            description=description or '',
            performed_on=performed_on,
            used_parts=used_parts or [],
        ),
    )
    if next_due:
        button.last_maintenance = performed_on
        button.next_maintenance = next_due
        button.save(update_fields=['last_maintenance', 'next_maintenance'])
    active_notices(button).delete()
    plan_name = (button.plan.name or '')[:255]
    button_label = (name or 'Botón')[:255]
    responsible_name = (worker_name or '')[:301]
    confirmations = []
    for recipient in sorted({pk for pk in affected if pk}):
        message = (f'Tu mantención fue aceptada con éxito. {button_label} · Plano {plan_name}.'
                   if recipient == worker_id else '')
        item, _ = MaintenanceNotification.objects.update_or_create(
            kind=MaintenanceNotification.Kind.CONFIRMED, maintenance_key=button.maintenance_key, recipient_id=recipient,
            defaults=dict(responsible_id=worker_id, responsible_name=responsible_name,
                          last_maintenance=performed_on, due_date=next_due, plan_name=plan_name,
                          button_name=button_label, day=timezone.localdate(), button_deleted=False,
                          message=message, created_at=timezone.now()),
        )
        confirmations.append(item.pk)
    if confirmations:
        reset_push(MaintenanceNotification.objects.filter(pk__in=confirmations))


@transaction.atomic
def review_report(report, reviewer, *, accept):
    button = published_button(report.maintenance_key, lock=True)
    report = MaintenanceSubmission.objects.select_for_update().filter(
        pk=report.pk, status=MaintenanceSubmission.Status.PENDING,
    ).first()
    if report is None:
        raise ValidationError('Este reporte ya fue revisado.')
    responsible, supervisors = button_users(button, sync=True) if button else ([], [])
    if reviewer not in supervisors:
        if button is not None:
            raise PermissionDenied
        raise ValidationError('Esta mantención ya no está disponible para revisión.')
    previous_reviewers = set(
        MaintenanceNotification.objects.filter(review_report=report).values_list('recipient_id', flat=True)
    )
    affected = {user.pk for user in (*responsible, *supervisors)} | previous_reviewers
    if report.submitted_by_id:
        affected.add(report.submitted_by_id)
    same_cycle = matches_cycle(button, report)
    if accept:
        if not same_cycle:
            raise ValidationError('La programación cambió. Rechaza este reporte para cerrar la revisión.')
        confirmed_parts = confirm_maintenance_parts(submission=report)
        performed_on = timezone.localdate(report.created_at) if report.created_at else timezone.localdate()
        confirm_button_maintenance(button, performed_on, report.title, report.description, report.submitted_by_id,
                                   report.responsible_name, report.button_name, affected, used_parts=confirmed_parts)
        if button and not button.plan.draft_of_id:
            from . import live_plans

            live_plans.changed(button.plan, reviewer)
    else:
        # Spare parts physically consumed in a submitted maintenance stay deducted even if rejected.
        confirm_maintenance_parts(submission=report)
        from .maintenance_alerts import REMINDER_LEAD_TIME
        due_soon_or_same = same_cycle or bool(
            button and button.next_maintenance and button.next_maintenance <= timezone.localdate() + REMINDER_LEAD_TIME
        )
        if button and button.next_maintenance and due_soon_or_same and report.submitted_by in responsible:
            active_notices(button).filter(recipient=report.submitted_by).delete()
            retry_notice, _ = MaintenanceNotification.objects.update_or_create(
                kind=MaintenanceNotification.Kind.RETRY, maintenance_key=button.maintenance_key,
                recipient=report.submitted_by,
                defaults=dict(
                    responsible=report.submitted_by, responsible_name=(report.responsible_name or '')[:301],
                    last_maintenance=button.last_maintenance, due_date=button.next_maintenance,
                    plan_name=(button.plan.name or '')[:255], button_name=(report.button_name or 'Botón')[:255],
                    day=timezone.localdate(), button_deleted=False, created_at=timezone.now(),
                ),
            )
            reset_push(MaintenanceNotification.objects.filter(pk=retry_notice.pk))
    mark_for_cleanup(report, actor=reviewer, restore_parts=False)
    touch_inboxes(affected)
    transaction.on_commit(push_worker_wakeup.set)
    return report


def active_notices(button):
    return MaintenanceNotification.objects.filter(maintenance_key=button.maintenance_key,
                                                  kind__in=ACTION_KINDS, button_deleted=False)


def refresh_button_inboxes(button, previous=None, *, users=None, created=False):
    if not button.maintenance_key:
        return
    if created and previous is None:
        from .maintenance_alerts import REMINDER_LEAD_TIME
        if not button.next_maintenance or button.next_maintenance > timezone.localdate() + REMINDER_LEAD_TIME:
            return
    if users is None:
        users = eligible_users(sync=True)
    responsible, supervisors = roles_for_button(button, users)
    old_responsible, old_supervisors = roles_for_button(previous, users) if previous else ([], [])
    alerts = active_notices(button)
    obsolete = alerts if button.next_maintenance is None else alerts.exclude(
        recipient_id__in=[user.pk for user in responsible],
        last_maintenance=button.last_maintenance, due_date=button.next_maintenance,
    )
    affected = set(obsolete.values_list('recipient_id', flat=True))
    obsolete.delete()
    today = timezone.localdate()
    from .maintenance_alerts import REMINDER_LEAD_TIME
    if button.next_maintenance and button.next_maintenance <= today + REMINDER_LEAD_TIME:
        record_notifications(button, today, responsible)
    pending_report = MaintenanceSubmission.objects.select_for_update().filter(
        maintenance_key=button.maintenance_key, status=MaintenanceSubmission.Status.PENDING,
    ).first()
    if pending_report:
        affected |= sync_review_notices(pending_report, supervisors)
    from .maintenance_assignments import repair_reviewers
    from .models import DefectRepair
    review_repairs = list(DefectRepair.objects.filter(
        maintenance_key=button.maintenance_key, status=DefectRepair.Status.REVIEW,
    ))
    new_inspect = []
    for task in review_repairs:
        reviewer_ids = {user.pk for user in repair_reviewers(task, button=button, users=users) if user.pk}
        inspect_qs = MaintenanceNotification.objects.filter(
            repair=task, kind=MaintenanceNotification.Kind.INSPECT,
        )
        previous_ids = set(inspect_qs.values_list('recipient_id', flat=True))
        stale_ids = previous_ids - reviewer_ids
        if stale_ids:
            inspect_qs.filter(recipient_id__in=stale_ids).delete()
            affected |= stale_ids
        missing_ids = reviewer_ids - previous_ids
        if missing_ids:
            for recipient_id in sorted(missing_ids):
                new_inspect.append(MaintenanceNotification(
                    kind=MaintenanceNotification.Kind.INSPECT,
                    repair=task,
                    recipient_id=recipient_id,
                    maintenance_key=task.maintenance_key,
                    day=today,
                    plan_name=(task.plan_name or '')[:255],
                    button_name=(task.button_name or 'Botón')[:255],
                    sender_name=(task.assignee_name or '')[:301],
                    message=f'Revisa el arreglo informado por {task.assignee_name}.',
                ))
            affected |= missing_ids
    if new_inspect:
        MaintenanceNotification.objects.bulk_create(new_inspect, ignore_conflicts=True)
        transaction.on_commit(push_worker_wakeup.set)
    touch_inboxes(affected | {user.pk for user in (*responsible, *supervisors, *old_responsible, *old_supervisors)})


def archive_deleted_button(button):
    """Remove all notifications and open work tied to a deleted published button."""
    if button.plan.draft_of_id:
        return
    from uuid import UUID
    from django.db.models import Q
    from .maintenance_alerts import button_name
    from .models import DefectRepair, ResolvedDefect
    from .repair_evidence import release_evidence

    key = button.maintenance_key
    model = type(button)
    is_motor = isinstance(button, Motor)
    label_field = 'name' if is_motor else 'label'
    if key:
        pdf_qs = PdfMarker.objects.filter(plan__draft_of__isnull=True, maintenance_key=key)
        motor_qs = Motor.objects.filter(plan__draft_of__isnull=True, maintenance_key=key)
        if is_motor:
            motor_qs = motor_qs.exclude(pk=button.pk)
        else:
            pdf_qs = pdf_qs.exclude(pk=button.pk)
        exclusive_key = not pdf_qs.exists() and not motor_qs.exists()
    else:
        exclusive_key = False
    affected = set()

    repair_ids_from_defects = []
    for row in (button.maintenance_defects or []):
        raw_id = row.get('repair_id') if isinstance(row, dict) else None
        if raw_id:
            try:
                repair_ids_from_defects.append(UUID(str(raw_id)))
            except (TypeError, ValueError):
                pass
    repair_q = Q()
    if repair_ids_from_defects:
        repair_q |= Q(pk__in=repair_ids_from_defects)
    if exclusive_key:
        repair_q |= Q(maintenance_key=key)
    if repair_q:
        repairs = list(DefectRepair.objects.select_for_update().filter(repair_q))
        all_repair_ids = [task.pk for task in repairs]
        if all_repair_ids:
            repair_notices = MaintenanceNotification.objects.filter(repair_id__in=all_repair_ids)
            affected.update(repair_notices.values_list('recipient_id', flat=True))
            repair_notices.delete()
        open_repair_ids = []
        for task in repairs:
            if task.status != DefectRepair.Status.DONE:
                if task.status == DefectRepair.Status.REVIEW:
                    confirm_maintenance_parts(repair=task)
                release_evidence(task)
                ResolvedDefect.objects.get_or_create(pk=task.pk)
                if task.assignee_id:
                    affected.add(task.assignee_id)
                if task.assigned_by_id:
                    affected.add(task.assigned_by_id)
                open_repair_ids.append(task.pk)
        if open_repair_ids:
            DefectRepair.objects.filter(pk__in=open_repair_ids).delete()

    defect_q = Q()
    if exclusive_key:
        defect_q |= Q(maintenance_key=key)
    label = button_name(button)
    raw_label = (getattr(button, label_field, '') or '').strip()
    if raw_label:
        same_label = model.objects.filter(
            plan_id=button.plan_id, **{f'{label_field}__iexact': label},
        ).exclude(pk=button.pk).exists()
    else:
        same_label = False
    if not same_label:
        defect_q |= Q(maintenance_key__isnull=True, plan_name=button.plan.name, button_name=label)
    elif button.maintenance_defects:
        piece_q = Q()
        for row in button.maintenance_defects:
            piece = row.get('key', '').strip() if isinstance(row, dict) else ''
            if piece:
                piece_q |= Q(title=piece[:120]) | Q(message__contains=f'· {piece} ·')
        if piece_q:
            defect_q |= Q(maintenance_key__isnull=True, plan_name=button.plan.name, button_name=label) & piece_q
    if defect_q:
        defect_qs = MaintenanceNotification.objects.filter(
            kind=MaintenanceNotification.Kind.DEFECT,
        ).filter(defect_q)
        affected.update(defect_qs.values_list('recipient_id', flat=True))
        defect_qs.delete()

    if exclusive_key:
        for report in MaintenanceSubmission.objects.select_for_update().filter(
            maintenance_key=key, status__in=OPEN_STATUSES,
        ):
            review_notices = MaintenanceNotification.objects.filter(review_report=report)
            affected.update(review_notices.values_list('recipient_id', flat=True))
            if report.submitted_by_id:
                affected.add(report.submitted_by_id)
            uploading = report.status == report.Status.UPLOADING
            if not uploading:
                confirm_maintenance_parts(submission=report)
            if report.drive_images:
                mark_for_cleanup(report, restore_parts=uploading)
                transaction.on_commit(lambda r=report: cleanup_report(r))
            else:
                if uploading:
                    restore_maintenance_parts(
                        submission=report,
                        note=f'Devolución de mantención: {report.button_name or ""}'.strip(),
                    )
                review_notices.delete()
                report.delete()
        remaining = MaintenanceNotification.objects.filter(maintenance_key=key)
        affected.update(remaining.values_list('recipient_id', flat=True))
        remaining.delete()
        LatestMaintenance.objects.filter(pk=key).delete()

    if affected:
        touch_inboxes(affected)


def archive_plan_buttons(plan, buttons):
    if not plan.draft_of_id:
        for button in buttons.select_for_update().order_by('pk'):
            button.plan = plan
            archive_deleted_button(button)


def cleanup_reports():
    from .repair_evidence import cleanup_repair_evidence
    cleanup_repair_evidence()
    cutoff = timezone.now() - timedelta(hours=1)
    for stale in MaintenanceSubmission.objects.filter(
        status=MaintenanceSubmission.Status.UPLOADING, created_at__lt=cutoff,
    ):
        mark_for_cleanup(stale)
    queue = MaintenanceSubmission.objects.filter(status=MaintenanceSubmission.Status.CLEANUP).order_by('created_at')
    reports = list(queue[:20])
    if not reports:
        return
    try:
        drive = EvidenceDrive() if any(report.drive_images for report in reports) else None
    except EvidenceUnavailable:
        logger.warning('Drive no está disponible para retirar evidencia temporal de mantención.')
        return
    for report in reports:
        cleanup_report(report, drive)
