"""Spare parts inventory queries, atomic stock consumption and threshold alerts."""
import json
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db.models import Case, F, IntegerField, Q, Value, When
from django.db import transaction
from django.utils import timezone

from .authorization import is_administrator
from .device_push import push_worker_wakeup
from .maintenance_alerts import touch_inboxes
from .maintenance_assignments import eligible_users
from .models import (
    ButtonCategory,
    MaintenanceNotification,
    MaintenancePartUsage,
    SparePart,
    SparePartMovement,
)


MAX_PART_QUANTITY = 100000


def parse_uuid(raw):
    if not raw:
        return None
    try:
        return UUID(str(raw).strip())
    except (ValueError, TypeError, AttributeError):
        return None


def parse_optional_int(value, field_label):
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        raise ValidationError(f'El valor de {field_label} debe ser un número entero.')
    try:
        if isinstance(value, float):
            if not value.is_integer():
                raise ValidationError(f'El valor de {field_label} debe ser un número entero.')
            number = int(value)
        else:
            number = int(value)
    except (ValueError, TypeError, OverflowError):
        raise ValidationError(f'El valor de {field_label} debe ser un número entero.')
    if number < 0:
        raise ValidationError(f'El valor de {field_label} no puede ser negativo.')
    return number


def parse_parts_payload(raw):
    """Parse and consolidate [{spare_part_id, quantity}] from JSON string or list."""
    if raw is None or raw == '':
        return []
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return []
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValidationError('El formato de los repuestos seleccionados no es válido.') from exc
    else:
        data = raw
    if not isinstance(data, list):
        raise ValidationError('La lista de repuestos seleccionados no es válida.')
    merged = {}
    order = []
    for row in data:
        if not isinstance(row, dict):
            raise ValidationError('Cada repuesto seleccionado debe incluir identificador y cantidad.')
        raw_id = row.get('spare_part_id')
        raw_qty = row.get('quantity')
        if isinstance(raw_id, bool) or raw_id is None or raw_id == '':
            raise ValidationError('Selecciona un repuesto válido.')
        try:
            part_id = int(raw_id)
        except (ValueError, TypeError) as exc:
            raise ValidationError('Selecciona un repuesto válido.') from exc
        if part_id <= 0:
            raise ValidationError('Selecciona un repuesto válido.')
        if isinstance(raw_qty, bool) or raw_qty is None or raw_qty == '':
            raise ValidationError('Indica la cantidad utilizada de cada repuesto.')
        if isinstance(raw_qty, float) and not raw_qty.is_integer():
            raise ValidationError('La cantidad utilizada debe ser un número entero.')
        try:
            qty = int(raw_qty)
        except (ValueError, TypeError, OverflowError) as exc:
            raise ValidationError('La cantidad utilizada debe ser un número entero.') from exc
        if qty < 1 or qty > MAX_PART_QUANTITY:
            raise ValidationError(f'La cantidad por repuesto debe estar entre 1 y {MAX_PART_QUANTITY}.')
        if part_id not in merged:
            order.append(part_id)
            merged[part_id] = 0
        merged[part_id] += qty
        if merged[part_id] > MAX_PART_QUANTITY:
            raise ValidationError(f'La cantidad por repuesto debe estar entre 1 y {MAX_PART_QUANTITY}.')
    return [(part_id, merged[part_id]) for part_id in order]


def stock_state_for(part):
    if part.stock is None:
        return 'none'
    if part.stock == 0:
        return 'out'
    if part.is_low_stock:
        return 'low'
    return 'ok'


def serialize_part(part, *, preferred_category_id=None):
    preferred = str(preferred_category_id) if preferred_category_id else ''
    category_id = str(part.category_id) if part.category_id else None
    return {
        'id': part.pk,
        'name': part.name,
        'code': part.code,
        'description': part.description,
        'is_mandatory': part.is_mandatory,
        'stock': part.stock,
        'min_stock': part.min_stock,
        'alert_enabled': part.alert_enabled,
        'low_stock_alert_active': part.low_stock_alert_active,
        'is_low_stock': part.is_low_stock,
        'category_id': category_id,
        'category_name': part.category.name if part.category else '',
        'category_match': bool(preferred and category_id and preferred == category_id),
        'stock_state': stock_state_for(part),
    }


def search_spare_parts(*, query='', category_id=None, filter_category='', mandatory='', stock_state=''):
    qs = SparePart.objects.select_related('category')
    cleaned = ' '.join((query or '').split())
    if cleaned:
        qs = qs.filter(
            Q(name__icontains=cleaned)
            | Q(code__icontains=cleaned)
            | Q(description__icontains=cleaned)
            | Q(category__name__icontains=cleaned)
        )
    if mandatory == 'required':
        qs = qs.filter(is_mandatory=True)
    elif mandatory == 'optional':
        qs = qs.filter(is_mandatory=False)
    if filter_category == 'none':
        qs = qs.filter(category__isnull=True)
    elif filter_category:
        parsed_filter = parse_uuid(filter_category)
        if parsed_filter:
            qs = qs.filter(category_id=parsed_filter)
        else:
            qs = qs.none()
    if stock_state == 'low':
        qs = qs.filter(stock__isnull=False, min_stock__isnull=False, stock__lte=F('min_stock'))
    elif stock_state == 'out':
        qs = qs.filter(stock=0)

    preferred_uuid = parse_uuid(category_id)
    if preferred_uuid:
        qs = qs.annotate(
            category_rank=Case(
                When(category_id=preferred_uuid, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            )
        ).order_by('category_rank', 'name_key', 'id')
    else:
        qs = qs.order_by('name_key', 'id')
    return qs, preferred_uuid


def active_administrators():
    from .tenant_runtime import schema_override, using_schema, workspace, workspace_user

    company = workspace.get()
    if company:
        from django.conf import settings
        from .models import CompanyAccount, CompanyAdminSetup

        if schema_override.get() == company.schema:
            with using_schema(settings.PLANOS_DATABASE_SCHEMA):
                accounts = [
                    *CompanyAdminSetup.objects.filter(company_id=company.company_id),
                    *CompanyAccount.objects.filter(company_id=company.company_id, role='administrator'),
                ]
            return [workspace_user(account) for account in accounts]
    return [user for user in eligible_users() if user.is_active and is_administrator(user)]


def sync_low_stock_alerts(parts):
    """Create a low-stock notification once per drop cycle, and reset when replenished."""
    if not parts:
        return
    admins = None
    notified_recipients = set()
    today = timezone.localdate()
    notifications = []
    for part in parts:
        if part.should_alert:
            if not part.low_stock_alert_active:
                if admins is None:
                    admins = active_administrators()
                category_name = part.category.name[:80] if part.category else ''
                title = f'Stock bajo: {part.name}'[:120]
                kind_label = 'Obligatorio' if part.is_mandatory else 'No obligatorio'
                message = (
                    f'El repuesto "{part.name}" ({kind_label}) tiene {part.stock} unidad(es) '
                    f'disponible(s) (límite configurado: {part.min_stock}).'
                )
                for recipient in admins:
                    notifications.append(MaintenanceNotification(
                        kind=MaintenanceNotification.Kind.LOW_STOCK,
                        spare_part=part,
                        recipient=recipient,
                        responsible=None,
                        responsible_name='',
                        maintenance_key=None,
                        day=today,
                        plan_name='Inventario de repuestos',
                        button_name=part.name[:255],
                        category_name=category_name,
                        title=title,
                        message=message,
                    ))
                    notified_recipients.add(recipient.pk)
                part.low_stock_alert_active = True
                part.save(update_fields=['low_stock_alert_active'])
        else:
            stale_alerts = MaintenanceNotification.objects.filter(
                kind=MaintenanceNotification.Kind.LOW_STOCK, spare_part=part,
            )
            stale_recipients = set(stale_alerts.values_list('recipient_id', flat=True))
            if stale_recipients:
                stale_alerts.delete()
                notified_recipients.update(stale_recipients)
            if part.low_stock_alert_active:
                part.low_stock_alert_active = False
                part.save(update_fields=['low_stock_alert_active'])

    if notifications:
        MaintenanceNotification.objects.bulk_create(notifications)
    if notified_recipients:
        touch_inboxes(notified_recipients)
        transaction.on_commit(push_worker_wakeup.set)


def _check_part_availability(part_map, items):
    for part_id, qty in items:
        part = part_map.get(part_id)
        if part is None:
            raise ValidationError('Uno de los repuestos seleccionados ya no está disponible en el inventario.')
        if part.stock is not None and part.stock < qty:
            raise ValidationError(
                f'Stock insuficiente para "{part.name}": disponible {part.stock}, solicitado {qty}.'
            )


def validate_parts_availability(items):
    if not items:
        return
    ids = [part_id for part_id, _ in items]
    part_map = SparePart.objects.in_bulk(ids)
    _check_part_availability(part_map, items)


@transaction.atomic
def apply_maintenance_parts(items, *, actor, submission=None, repair=None, maintenance_key=None, note=''):
    """Validate, lock in PK order and deduct stock atomically when sending a report."""
    if not items:
        return []
    ids = sorted({part_id for part_id, _ in items})
    locked_parts = list(SparePart.objects.select_for_update(of=('self',)).select_related('category').filter(pk__in=ids).order_by('pk'))
    part_map = {part.pk: part for part in locked_parts}
    _check_part_availability(part_map, items)

    changed_parts = []
    usages = []
    movements = []
    cleaned_note = (note or '')[:255]
    for part_id, qty in items:
        part = part_map[part_id]
        deducted = part.stock is not None
        if deducted:
            part.stock -= qty
            part.save(update_fields=['stock', 'updated_at'])
            changed_parts.append(part)
            movements.append(SparePartMovement(
                spare_part=part,
                movement_type=SparePartMovement.MovementType.MAINTENANCE,
                delta=-qty,
                stock_after=part.stock,
                note=cleaned_note,
                actor=actor,
            ))
        usages.append(MaintenancePartUsage(
            submission=submission,
            repair=repair,
            maintenance_key=maintenance_key,
            spare_part=part,
            part_name=part.name[:120],
            part_code=part.code[:60],
            category_name=(part.category.name[:80] if part.category else ''),
            is_mandatory=part.is_mandatory,
            quantity=qty,
            stock_deducted=deducted,
            status=MaintenancePartUsage.Status.RESERVED,
            created_by=actor,
        ))
    if usages:
        MaintenancePartUsage.objects.bulk_create(usages)
    if movements:
        SparePartMovement.objects.bulk_create(movements)
    if changed_parts:
        sync_low_stock_alerts(changed_parts)
    return usages


def usage_summary_rows(usages):
    return [
        {
            'name': usage.part_name,
            'code': usage.part_code,
            'quantity': usage.quantity,
            'category_name': usage.category_name,
            'is_mandatory': usage.is_mandatory,
        }
        for usage in usages
    ]


@transaction.atomic
def confirm_maintenance_parts(*, submission=None, repair=None):
    if submission is not None:
        qs = MaintenancePartUsage.objects.filter(submission=submission, status=MaintenancePartUsage.Status.RESERVED)
    elif repair is not None:
        qs = MaintenancePartUsage.objects.filter(repair=repair, status=MaintenancePartUsage.Status.RESERVED)
    else:
        return []
    usages = list(qs.order_by('pk'))
    if not usages:
        return []
    MaintenancePartUsage.objects.filter(pk__in=[usage.pk for usage in usages]).update(
        status=MaintenancePartUsage.Status.APPLIED,
    )
    return usage_summary_rows(usages)


@transaction.atomic
def restore_maintenance_parts(*, submission=None, repair=None, actor=None, note='Devolución por rechazo de mantención'):
    if submission is not None:
        qs = MaintenancePartUsage.objects.select_for_update().filter(
            submission=submission, status=MaintenancePartUsage.Status.RESERVED,
        )
    elif repair is not None:
        qs = MaintenancePartUsage.objects.select_for_update().filter(
            repair=repair, status=MaintenancePartUsage.Status.RESERVED,
        )
    else:
        return
    usages = list(qs.order_by('pk'))
    if not usages:
        return
    part_ids = sorted({usage.spare_part_id for usage in usages if usage.stock_deducted and usage.spare_part_id})
    part_map = {}
    if part_ids:
        locked = SparePart.objects.select_for_update(of=('self',)).select_related('category').filter(pk__in=part_ids).order_by('pk')
        part_map = {part.pk: part for part in locked}

    restored_parts = []
    movements = []
    cleaned_note = (note or '')[:255]
    for usage in usages:
        if usage.stock_deducted and usage.spare_part_id in part_map:
            part = part_map[usage.spare_part_id]
            if part.stock is not None:
                part.stock += usage.quantity
                part.save(update_fields=['stock', 'updated_at'])
                if part not in restored_parts:
                    restored_parts.append(part)
                movements.append(SparePartMovement(
                    spare_part=part,
                    movement_type=SparePartMovement.MovementType.REVERSAL,
                    delta=usage.quantity,
                    stock_after=part.stock,
                    note=cleaned_note,
                    actor=actor,
                ))
    MaintenancePartUsage.objects.filter(pk__in=[usage.pk for usage in usages]).update(
        status=MaintenancePartUsage.Status.RESTORED,
    )
    if movements:
        SparePartMovement.objects.bulk_create(movements)
    if restored_parts:
        sync_low_stock_alerts(restored_parts)
