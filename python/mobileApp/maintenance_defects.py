"""Validate reported defects and send alerts when those changes are published."""
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .accounts import is_primary_administrator
from .authorization import is_administrator
from .device_push import push_worker_wakeup
from .maintenance_alerts import account_name, button_name, touch_inboxes
from .models import CompanyAccount, CompanyAdminSetup, DefectRepair, MaintenanceNotification, ResolvedDefect
from .notification_recipients import recipient_catalog
from .tenant_runtime import workspace, workspace_user


def clean_defects(rows, *, keep_recipients=True):
    if not isinstance(rows, list):
        raise ValidationError('La lista de desperfectos no es válida.')
    result, keys = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValidationError('El desperfecto no es válido.')
        key, value = row.get('key'), row.get('value')
        if not isinstance(key, str) or not 1 <= len(key.strip()) <= 100:
            raise ValidationError('Ingresa el nombre de la pieza (hasta 100 caracteres).')
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 2000:
            raise ValidationError('Describe el desperfecto (hasta 2.000 caracteres).')
        key = key.strip()
        if key.casefold() in keys:
            raise ValidationError('Registra cada pieza una sola vez.')
        keys.add(key.casefold())
        urgency = row.get('urgency')
        if type(urgency) not in (int, float) or not 1 <= urgency <= 10:
            raise ValidationError('Indica una urgencia entre 1 y 10.')
        recipient = row.get('recipient', '') if keep_recipients else ''
        if not isinstance(recipient, str) or len(recipient) > 64:
            raise ValidationError('El usuario elegido para la alerta no es válido.')
        result.append({'key': key, 'value': value.strip(), 'urgency': urgency, 'recipient': recipient})
    return result


def can_receive_repair(account):
    if isinstance(account, CompanyAdminSetup):
        return True
    profile = account if isinstance(account, CompanyAccount) else getattr(account, 'app_profile', None)
    return not profile or profile.role in ('worker', 'administrator')


def edit_defects(raw, button, user, catalog):
    rows = clean_defects(raw)
    previous = {row['key'].casefold(): row for row in button.maintenance_defects}
    assigned = {row['repair_id'] for row in previous.values() if row.get('repair_id')}
    locked = {
        str(pk) for pk in DefectRepair.objects.filter(pk__in=assigned).exclude(status=DefectRepair.Status.DONE).values_list('pk', flat=True)
    }
    retained = set()
    for row, submitted in zip(rows, raw):
        old = previous.get(row['key'].casefold(), {})
        repair_id = old.get('repair_id')
        if submitted.get('repair_id') and submitted['repair_id'] != repair_id:
            raise ValidationError('La solicitud cambió. Vuelve a abrir el botón.')
        assign = submitted.get('assign_repair', bool(repair_id))
        if type(assign) is not bool:
            raise ValidationError('La asignación del arreglo no es válida.')
        if repair_id and (repair_id in locked or not is_administrator(user)):
            if not assign or any(old[field] != value for field, value in row.items()):
                raise ValidationError('Este desperfecto tiene un arreglo asignado.')
            retained.add(repair_id)
        if assign:
            if not repair_id and not is_administrator(user):
                raise PermissionDenied
            if not row['recipient']:
                raise ValidationError('Elige al usuario encargado del arreglo.')
            if not repair_id and (row['recipient'] not in catalog or not can_receive_repair(catalog[row['recipient']][0])):
                raise ValidationError('Elige un trabajador o administrador activo para realizar el arreglo.')
            row['repair_id'] = repair_id or str(uuid4())
    if locked - retained:
        raise ValidationError('El arreglo asignado debe resolverse desde el buzón.')
    return rows


def restore_defects(raw, *, restore, maintenance_key=None):
    rows = clean_defects(raw, keep_recipients=restore)
    if not restore:
        return rows
    try:
        tagged = {index: UUID(item['repair_id']) for index, item in enumerate(raw) if item.get('repair_id')}
    except (TypeError, AttributeError, ValueError):
        raise ValidationError('La referencia del arreglo no es válida.')
    if not tagged:
        return rows
    resolved = set(ResolvedDefect.objects.filter(pk__in=tagged.values()).values_list('pk', flat=True))
    active = set(DefectRepair.objects.filter(pk__in=tagged.values(), maintenance_key=maintenance_key).exclude(status=DefectRepair.Status.DONE)
                 .values_list('pk', flat=True))
    for index, pk in tagged.items():
        if pk in active:
            rows[index]['repair_id'] = str(pk)
    return [row for index, row in enumerate(rows) if tagged.get(index) not in resolved]


def notify_defects(changes, sender, *, catalog=None):
    pending = []
    removed_defects = []
    for button, before in changes:
        previous = {row['key'].casefold(): row for row in before}
        after = {row['key'].casefold(): row for row in button.maintenance_defects}
        replaced_ids = [old['repair_id'] for key, old in previous.items() if old.get('repair_id') and old != after.get(key)]
        if DefectRepair.objects.filter(pk__in=replaced_ids).exclude(status=DefectRepair.Status.DONE).exists():
            raise ValidationError('El arreglo de este botón cambió. Vuelve a abrir el plano.')
        for key, old in previous.items():
            if key not in after and not old.get('repair_id'):
                removed_defects.append((button, old))
        for row in button.maintenance_defects:
            old = previous.get(row['key'].casefold(), {})
            updated = any(row[field] != old.get(field) for field in ('key', 'value', 'urgency'))
            primary = updated and row['urgency'] > 7
            assigning = bool(row.get('repair_id') and row['repair_id'] != old.get('repair_id'))
            if assigning and not is_administrator(sender):
                raise PermissionDenied
            selected = row['recipient'] if assigning or updated or row['recipient'] != old.get('recipient') else ''
            if primary or selected:
                pending.append((button, row, primary, selected, assigning))
    if removed_defects:
        removed_recipients = set()
        for button, old in removed_defects:
            piece_name = old['key']
            label = button_name(button)
            match_q = Q(plan_name=button.plan.name, button_name=label, message__contains=f'· {piece_name} ·')
            if button.maintenance_key:
                match_q = Q(maintenance_key=button.maintenance_key, title=piece_name[:120]) | match_q
            stale_qs = MaintenanceNotification.objects.filter(
                kind=MaintenanceNotification.Kind.DEFECT, button_deleted=False,
            ).filter(match_q)
            removed_recipients.update(stale_qs.values_list('recipient_id', flat=True))
            stale_qs.delete()
        if removed_recipients:
            touch_inboxes(removed_recipients)
    if not pending:
        return
    new_ids = [row['repair_id'] for _, row, _, _, assigning in pending if assigning]
    if (DefectRepair.objects.filter(pk__in=new_ids).exists()
            or ResolvedDefect.objects.filter(pk__in=new_ids).exists()):
        raise ValidationError('La solicitud de arreglo ya cambió. Vuelve a abrir el plano.')

    company = workspace.get()
    if catalog is None:
        catalog = recipient_catalog(company)
    primary_key = next((key for key, (account, _) in catalog.items()
                        if (isinstance(account, CompanyAdminSetup) if company else is_primary_administrator(account))), None)
    if primary_key is None and any(primary for _, _, primary, _, _ in pending) and not getattr(settings, 'PLANOS_ANDROID', False):
        raise ValidationError('Se necesita un administrador principal activo para enviar la alerta de urgencia.')
    if any(selected and selected not in catalog for _, _, _, selected, _ in pending):
        raise ValidationError('El usuario elegido ya no está disponible. Selecciona otra cuenta para la alerta.')
    if any(assigning and not can_receive_repair(catalog[selected][0]) for _, _, _, selected, assigning in pending):
        raise ValidationError('La cuenta seleccionada ya no puede realizar arreglos.')
    sender_name = account_name(sender)
    day = timezone.localdate()
    recipients, names, notices = {}, {}, []
    for button, row, primary, selected, assigning in pending:
        recipient_keys = {key for key in (selected, primary_key if primary else None) if key}
        if button.pk not in names:
            names[button.pk] = button_name(button)
        name = names[button.pk]
        urgency = str(float(row['urgency'])).replace('.', ',')
        for key in sorted(recipient_keys):
            if key not in recipients:
                account = catalog[key][0]
                recipients[key] = workspace_user(account).pk if company else account.pk
            repair = None
            if assigning and key == selected:
                label = catalog[key][1]
                repair = DefectRepair.objects.create(
                    pk=row['repair_id'], maintenance_key=button.maintenance_key, plan_key=button.plan.cloud_key,
                    plan_name=button.plan.name, button_name=name, piece=row['key'], defect=row['value'],
                    assigned_by=sender, assignee_id=recipients[key], assigner_name=sender_name, assignee_name=label,
                )
            notices.append(MaintenanceNotification(
                kind=MaintenanceNotification.Kind.REPAIR if repair else MaintenanceNotification.Kind.DEFECT,
                repair=repair, recipient_id=recipients[key], day=day,
                maintenance_key=button.maintenance_key,
                title='' if repair else row['key'][:120],
                sender_name=sender_name, plan_name=button.plan.name, button_name=name,
                message=f"Urgencia {urgency}/10 · {row['key']} · {name}", description=row['value'],
            ))
    MaintenanceNotification.objects.bulk_create(notices, batch_size=500)
    touch_inboxes(recipients.values())
    transaction.on_commit(push_worker_wakeup.set)
