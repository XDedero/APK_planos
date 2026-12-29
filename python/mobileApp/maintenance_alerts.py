"""Send advance reminders and keep overdue alerts current in maintenance inboxes."""
from datetime import timedelta
import logging
from threading import Thread
from time import monotonic
from uuid import uuid4

from django.conf import settings
from django.db import DatabaseError, close_old_connections, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from .device_push import deliver_push_notifications, push_worker_wakeup, reset_push
from .maintenance_assignments import assigned_buttons, can_report, eligible_users, roles_for_button
from .models import LatestMaintenance, MaintenanceInboxState, MaintenanceNotification, Motor, PdfMarker


logger = logging.getLogger(__name__)
REMINDER_LEAD_TIME = timedelta(days=2)
NOTIFICATION_TTL = timedelta(hours=24)
PUSH_POLL_INTERVAL = 10
MAINTENANCE_CHECK_INTERVAL = 60
CLEANUP_INTERVAL = 300
ACTION_KINDS = MaintenanceNotification.ACTION_KINDS


def exempt_from_expiration_q():
    from .models import DefectRepair, MaintenanceSubmission
    return (
        Q(button_deleted=False)
        & (
            Q(kind__in=(
                MaintenanceNotification.Kind.ALERT,
                MaintenanceNotification.Kind.RETRY,
                MaintenanceNotification.Kind.DEFECT,
            ))
            | Q(
                kind=MaintenanceNotification.Kind.REVIEW,
                review_report__status__in=(
                    MaintenanceSubmission.Status.UPLOADING,
                    MaintenanceSubmission.Status.PENDING,
                ),
            )
            | Q(
                kind__in=(
                    MaintenanceNotification.Kind.REPAIR,
                    MaintenanceNotification.Kind.INSPECT,
                ),
                repair__status__in=(
                    DefectRepair.Status.OPEN,
                    DefectRepair.Status.REVIEW,
                ),
            )
        )
    )


def prune_expired_notifications(*, recipient=None, now=None):
    cutoff = (now or timezone.now()) - NOTIFICATION_TTL
    qs = MaintenanceNotification.objects.filter(
        Q(kind=MaintenanceNotification.Kind.UPDATE)
        | (Q(created_at__lte=cutoff) & ~exempt_from_expiration_q())
    )
    if recipient is not None:
        qs = qs.filter(recipient=recipient)
    expired = list(qs.values_list('pk', 'recipient_id'))
    if not expired:
        return 0
    pks = [pk for pk, _ in expired]
    affected = {recipient_id for _, recipient_id in expired}
    MaintenanceNotification.objects.filter(pk__in=pks).delete()
    touch_inboxes(affected)
    return len(pks)


def account_name(user):
    return user.get_full_name() or user.get_username()


def button_name(button):
    name = (button.name if isinstance(button, Motor) else button.label).strip()
    if name:
        return name
    buttons = button.plan.motors if isinstance(button, Motor) else button.plan.markers
    return f'Botón {buttons.filter(pk__lt=button.pk).count() + 1}'


def touch_inboxes(user_ids):
    ids = sorted({pk for pk in (user_ids or ()) if pk})
    if ids:
        revision = uuid4()
        MaintenanceInboxState.objects.bulk_create(
            [MaintenanceInboxState(user_id=pk, revision=revision) for pk in ids],
            update_conflicts=True, update_fields=['revision'], unique_fields=['user'],
        )


def record_notifications(button, today, responsible):
    users = {user.pk: user for user in responsible}
    if not users:
        return
    if LatestMaintenance.objects.filter(pk=button.maintenance_key, performed_on=today).exists():
        return
    waiting = MaintenanceNotification.objects.filter(
        kind=MaintenanceNotification.Kind.RETRY, maintenance_key=button.maintenance_key, recipient_id__in=users,
        last_maintenance=button.last_maintenance, due_date=button.next_maintenance,
        button_deleted=False,
    ).values_list('recipient_id', flat=True)
    recipients = set(users) - set(waiting)
    if not recipients:
        return
    due = button.next_maintenance
    kind = MaintenanceNotification.Kind.ALERT if due < today else MaintenanceNotification.Kind.REMINDER
    stale_retries = MaintenanceNotification.objects.filter(
        kind=MaintenanceNotification.Kind.RETRY, maintenance_key=button.maintenance_key,
        recipient_id__in=recipients, button_deleted=False,
    ).exclude(last_maintenance=button.last_maintenance, due_date=due)
    stale_retry_users = set(stale_retries.values_list('recipient_id', flat=True))
    if stale_retry_users:
        stale_retries.delete()
    notifications = MaintenanceNotification.objects.filter(
        kind=kind, maintenance_key=button.maintenance_key, recipient_id__in=recipients, button_deleted=False,
    ).order_by()
    refresh_ids = []
    rescheduled_ids = []
    if kind == MaintenanceNotification.Kind.REMINDER:
        existing = set(notifications.filter(
            last_maintenance=button.last_maintenance, due_date=due,
        ).values_list('recipient_id', flat=True))
    else:
        existing = set()
        for pk, recipient, day, previous_last, previous_due in notifications.values_list(
            'pk', 'recipient_id', 'day', 'last_maintenance', 'due_date',
        ):
            existing.add(recipient)
            rescheduled = (previous_last, previous_due) != (button.last_maintenance, due)
            if day < today or (day == today and rescheduled):
                refresh_ids.append(pk)
                if rescheduled:
                    rescheduled_ids.append(pk)
    missing = recipients - existing
    if not missing and not refresh_ids:
        if stale_retry_users:
            touch_inboxes(stale_retry_users)
        return
    context = dict(
        day=today, last_maintenance=button.last_maintenance, due_date=due, plan_name=button.plan.name,
        button_name=button_name(button), category_name=button.category.name if button.category_id else '',
    )
    changed = set(missing) | stale_retry_users
    for pk, recipient in notifications.filter(pk__in=refresh_ids, day__lte=today).values_list('pk', 'recipient_id'):
        notifications.filter(pk=pk).update(**context, responsible_id=recipient, responsible_name=account_name(users[recipient]))
        changed.add(recipient)
    if missing:
        MaintenanceNotification.objects.bulk_create([
            MaintenanceNotification(kind=kind, maintenance_key=button.maintenance_key, recipient_id=recipient,
                                    responsible_id=recipient, responsible_name=account_name(users[recipient]), **context)
            for recipient in missing
        ], ignore_conflicts=True)
    if rescheduled_ids:
        reset_push(notifications.filter(pk__in=rescheduled_ids))
    touch_inboxes(changed)
    if changed:
        transaction.on_commit(push_worker_wakeup.set)


def current_buttons(model):
    published = model.objects.filter(plan__draft_of__isnull=True, maintenance_key__isnull=False)
    # A cloud refresh may briefly leave two versions of the same button.
    newer = published.filter(maintenance_key=OuterRef('maintenance_key'), pk__gt=OuterRef('pk'))
    result = published.filter(~Exists(newer))
    return result.defer('plan__svg') if model is Motor else result


def generate_alerts(*, today=None, recipient=None):
    today = today or timezone.localdate()
    if recipient is not None and not can_report(recipient):
        return
    users = eligible_users() if recipient is None else [recipient]
    for model in (Motor, PdfMarker):
        pending = current_buttons(model).filter(next_maintenance__lte=today + REMINDER_LEAD_TIME)
        if recipient is not None:
            pending = assigned_buttons(pending, recipient, responsible=True)
        pending = pending.select_related('plan', 'category')
        for pk in pending.order_by('pk').values_list('pk', flat=True).iterator(chunk_size=200):
            with transaction.atomic():
                button = pending.select_for_update(of=('self',)).filter(pk=pk).first()
                if button is None:
                    continue
                responsible, _ = roles_for_button(button, users)
                record_notifications(button, today, responsible)
    # Clean stale ALERT/RETRY notices only for buttons that still exist (never touch standalone orphan fixtures).
    active_qs = MaintenanceNotification.objects.filter(
        kind__in=(MaintenanceNotification.Kind.ALERT, MaintenanceNotification.Kind.RETRY),
        button_deleted=False, maintenance_key__isnull=False,
    )
    if recipient is not None:
        active_qs = active_qs.filter(recipient=recipient)
    active_keys = set(active_qs.values_list('maintenance_key', flat=True).distinct())
    if active_keys:
        button_map = {}
        for model in (Motor, PdfMarker):
            for btn in current_buttons(model).filter(maintenance_key__in=active_keys).select_related('plan', 'category'):
                button_map[btn.maintenance_key] = btn
        stale_ids = []
        affected = set()
        for pk, mkey, rec_id, resp_id, last_m, due_d in active_qs.values_list(
            'pk', 'maintenance_key', 'recipient_id', 'responsible_id', 'last_maintenance', 'due_date',
        ):
            if resp_id != rec_id:
                continue
            btn = button_map.get(mkey)
            if btn is None:
                continue
            responsible_ids = {u.pk for u in roles_for_button(btn, users)[0]}
            if (rec_id not in responsible_ids
                    or btn.next_maintenance is None
                    or btn.next_maintenance > today + REMINDER_LEAD_TIME
                    or (last_m, due_d) != (btn.last_maintenance, btn.next_maintenance)):
                stale_ids.append(pk)
                affected.add(rec_id)
        if stale_ids:
            MaintenanceNotification.objects.filter(pk__in=stale_ids).delete()
            touch_inboxes(affected)


def generate_all_workspaces(*, check_maintenance=True, run_cleanup=None):
    from .maintenance_reports import cleanup_reports, restore_pending_review_notices

    if run_cleanup is None:
        run_cleanup = check_maintenance
    if check_maintenance:
        prune_expired_notifications()
        generate_alerts()
        restore_pending_review_notices()
    deliver_push_notifications()
    if run_cleanup:
        cleanup_reports()
    if not settings.PLANOS_CLOUD_MODE:
        return
    from .company_access import usable_companies
    from .models import CompanyAccount, CompanyAdminSetup, CompanyDriveConnection, RELONCAVI_COMPANY_ID, UserProfile
    from .tenant_runtime import Workspace, load_drive, schema_name, using_schema, workspace, workspace_is_ready, workspace_user

    companies = usable_companies().exclude(pk=RELONCAVI_COMPANY_ID)
    for company_id in companies.values_list('pk', flat=True):
        schema = schema_name(company_id)
        if not workspace_is_ready(schema):
            continue
        try:
            accounts, drive = [], None
            if check_maintenance:
                accounts = [
                    *CompanyAdminSetup.objects.filter(company_id=company_id),
                    *CompanyAccount.objects.filter(
                        company_id=company_id,
                        role__in=(UserProfile.Role.ADMINISTRATOR, UserProfile.Role.WORKER),
                    ),
                ]
            if run_cleanup:
                drive = load_drive(company_id, CompanyDriveConnection.objects.filter(company_id=company_id).first())
            with using_schema(schema):
                for account in accounts:
                    workspace_user(account)
                if check_maintenance:
                    prune_expired_notifications()
                    generate_alerts()
                    restore_pending_review_notices()
                deliver_push_notifications(schema=schema)
                if run_cleanup and drive:
                    token = workspace.set(Workspace(schema, str(company_id), {}, drive))
                    try:
                        cleanup_reports()
                    finally:
                        workspace.reset(token)
        except DatabaseError:
            logger.exception('No se pudieron generar las alertas de mantención del espacio %s.', schema)


def watch_for_maintenance_notifications():
    next_maintenance = 0
    next_cleanup = 0
    while True:
        push_worker_wakeup.clear()
        close_old_connections()
        try:
            now = monotonic()
            check_maintenance = now >= next_maintenance
            run_cleanup = now >= next_cleanup
            if check_maintenance:
                next_maintenance = now + MAINTENANCE_CHECK_INTERVAL
            if run_cleanup:
                next_cleanup = now + CLEANUP_INTERVAL
            generate_all_workspaces(check_maintenance=check_maintenance, run_cleanup=run_cleanup)
        except Exception:
            logger.exception('No se pudieron generar las alertas de mantención.')
        finally:
            close_old_connections()
        push_worker_wakeup.wait(PUSH_POLL_INTERVAL)


def start_maintenance_worker():
    Thread(target=watch_for_maintenance_notifications, name='maintenance-alerts', daemon=True).start()
