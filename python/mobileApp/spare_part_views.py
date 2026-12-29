"""API endpoints for managing the company's spare parts inventory."""
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import F
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_GET, require_POST

from .authorization import api_permissions, is_administrator
from .maintenance_alerts import touch_inboxes
from .models import ButtonCategory, MaintenanceNotification, SparePart, SparePartMovement
from .pdf_views import error_response, json_body
from .spare_parts import (
    MAX_PART_QUANTITY,
    parse_optional_int,
    parse_uuid,
    search_spare_parts,
    serialize_part,
    sync_low_stock_alerts,
)
from .workbook_service import positive_integer


def _category_options():
    return [
        {'id': str(cat.pk), 'name': cat.name}
        for cat in ButtonCategory.objects.order_by('name', 'pk')
    ]


def _inventory_summary():
    qs = SparePart.objects.all()
    return {
        'total': qs.count(),
        'mandatory': qs.filter(is_mandatory=True).count(),
        'low_stock': qs.filter(stock__isnull=False, min_stock__isnull=False, stock__lte=F('min_stock')).count(),
    }


def _clean_text(data, key, limit, *, default=''):
    value = data.get(key, default)
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ValidationError(f'El campo {key} debe ser texto.')
    cleaned = value.strip()
    if len(cleaned) > limit:
        raise ValidationError(f'El campo supera el máximo de {limit} caracteres.')
    return cleaned


@require_GET
@api_permissions()
def spare_parts_list(request):
    qs, preferred_uuid = search_spare_parts(
        query=request.GET.get('q', ''),
        category_id=request.GET.get('category_id'),
        filter_category=request.GET.get('filter_category', ''),
        mandatory=request.GET.get('mandatory', ''),
        stock_state=request.GET.get('stock_state', ''),
    )
    parts = [serialize_part(part, preferred_category_id=preferred_uuid) for part in qs]
    return JsonResponse({
        'parts': parts,
        'categories': _category_options(),
        'can_manage': is_administrator(request.user),
        'summary': _inventory_summary(),
    })


@require_POST
@api_permissions()
def manage_spare_part(request):
    if not is_administrator(request.user):
        return error_response('Solo los administradores pueden modificar el inventario de repuestos.', status=403)
    try:
        data = json_body(request)
        action = data.get('action')
        part_id = data.get('id')
        if action not in (None, '', 'create', 'update', 'delete'):
            raise ValidationError('La acción indicada no es válida.')
        if not action:
            action = 'update' if part_id else 'create'
        if action in ('update', 'delete'):
            if not part_id:
                raise ValidationError('Selecciona un repuesto válido.')
            part_id = positive_integer(part_id, 'Repuesto')

        with transaction.atomic():
            if action == 'delete':
                part = get_object_or_404(SparePart.objects.select_for_update(), pk=part_id)
                stale_alerts = MaintenanceNotification.objects.filter(
                    kind=MaintenanceNotification.Kind.LOW_STOCK, spare_part=part,
                )
                affected = set(stale_alerts.values_list('recipient_id', flat=True))
                if affected:
                    stale_alerts.delete()
                    touch_inboxes(affected)
                part.delete()
                return JsonResponse({'deleted': True, 'summary': _inventory_summary()})

            created = action == 'create'
            part = SparePart(created_by=request.user) if created else get_object_or_404(
                SparePart.objects.select_for_update(of=('self',)).select_related('category'), pk=part_id,
            )
            previous_stock = None if created else part.stock

            name = _clean_text(data, 'name', 120, default=part.name if not created else '')
            code = _clean_text(data, 'code', 60, default=part.code if not created else '')
            description = _clean_text(data, 'description', 2000, default=part.description if not created else '')

            mandatory = data.get('is_mandatory', part.is_mandatory if not created else True)
            if type(mandatory) is not bool:
                raise ValidationError('Indica si el repuesto es obligatorio o no obligatorio.')

            raw_stock = data.get('stock', part.stock if not created else None)
            raw_min = data.get('min_stock', part.min_stock if not created else None)
            stock = parse_optional_int(raw_stock, 'stock')
            min_stock = parse_optional_int(raw_min, 'cantidad límite')
            if stock is not None and stock > MAX_PART_QUANTITY * 10:
                raise ValidationError('El stock indicado es demasiado alto.')
            if min_stock is not None and min_stock > MAX_PART_QUANTITY * 10:
                raise ValidationError('La cantidad límite indicada es demasiado alta.')

            if 'alert_enabled' in data:
                alert_enabled = data['alert_enabled']
                if type(alert_enabled) is not bool:
                    raise ValidationError('Indica si la alerta por límite está activada.')
            else:
                alert_enabled = True if mandatory else (part.alert_enabled if not created else False)

            if 'category_id' in data:
                raw_cat = data.get('category_id')
                if raw_cat in (None, ''):
                    category = None
                else:
                    cat_uuid = parse_uuid(raw_cat)
                    if not cat_uuid:
                        raise ValidationError('La categoría seleccionada no es válida.')
                    category = ButtonCategory.objects.filter(pk=cat_uuid).first()
                    if category is None:
                        raise ValidationError('La categoría seleccionada ya no existe.')
            else:
                category = part.category if not created else None

            part.name = name
            part.code = code
            part.description = description
            part.is_mandatory = mandatory
            part.stock = stock
            part.min_stock = min_stock
            part.alert_enabled = alert_enabled
            part.category = category
            part.updated_by = request.user
            name_key = ' '.join(name.casefold().split())
            if name_key and SparePart.objects.filter(name_key=name_key).exclude(pk=part.pk).exists():
                raise ValidationError('Ya existe un repuesto con ese nombre en el inventario.')
            part.full_clean()
            part.save()

            if created and part.stock is not None:
                SparePartMovement.objects.create(
                    spare_part=part,
                    movement_type=SparePartMovement.MovementType.INITIAL,
                    delta=part.stock,
                    stock_after=part.stock,
                    note='Stock inicial del repuesto',
                    actor=request.user,
                )
            elif not created and part.stock != previous_stock:
                if part.stock is None:
                    SparePartMovement.objects.create(
                        spare_part=part,
                        movement_type=SparePartMovement.MovementType.ADJUST,
                        delta=-(previous_stock or 0),
                        stock_after=None,
                        note='Control de stock desactivado',
                        actor=request.user,
                    )
                else:
                    delta = part.stock - (previous_stock or 0)
                    SparePartMovement.objects.create(
                        spare_part=part,
                        movement_type=SparePartMovement.MovementType.ADJUST,
                        delta=delta,
                        stock_after=part.stock,
                        note='Stock inicial activado' if previous_stock is None else 'Edición manual de stock',
                        actor=request.user,
                    )
            sync_low_stock_alerts([part])
            part.refresh_from_db()
        return JsonResponse({'part': serialize_part(part), 'summary': _inventory_summary()})
    except (ValidationError, IntegrityError) as exc:
        if isinstance(exc, IntegrityError):
            return error_response('Ya existe un repuesto con ese nombre en el inventario.')
        return error_response(exc)


@require_POST
@api_permissions()
def adjust_spare_part_stock(request, part_id):
    if not is_administrator(request.user):
        return error_response('Solo los administradores pueden ajustar el stock de repuestos.', status=403)
    try:
        data = json_body(request)
        mode = data.get('mode')
        if mode not in ('restock', 'set'):
            raise ValidationError('Indica si deseas reponer o fijar un stock exacto.')
        amount = parse_optional_int(data.get('amount'), 'cantidad')
        if amount is None:
            raise ValidationError('Indica una cantidad válida.')
        if mode == 'restock' and amount < 1:
            raise ValidationError('La cantidad a reponer debe ser al menos 1.')
        if amount > MAX_PART_QUANTITY * 10:
            raise ValidationError('La cantidad indicada es demasiado alta.')
        note = _clean_text(data, 'note', 255, default='')

        with transaction.atomic():
            part = get_object_or_404(SparePart.objects.select_for_update(of=('self',)).select_related('category'), pk=part_id)
            if part.stock is None:
                raise ValidationError(
                    'Este repuesto no obligatorio no lleva control de stock. '
                    'Edítalo si deseas activar el control de unidades.'
                )
            previous = part.stock
            new_stock = (previous + amount) if mode == 'restock' else amount
            if new_stock > MAX_PART_QUANTITY * 10:
                raise ValidationError('El stock resultante supera el máximo permitido.')
            delta = new_stock - previous
            part.stock = new_stock
            part.updated_by = request.user
            part.save(update_fields=['stock', 'updated_by', 'updated_at'])
            if delta != 0:
                SparePartMovement.objects.create(
                    spare_part=part,
                    movement_type=(
                        SparePartMovement.MovementType.RESTOCK if mode == 'restock'
                        else SparePartMovement.MovementType.ADJUST
                    ),
                    delta=delta,
                    stock_after=part.stock,
                    note=note or ('Reposición de inventario' if mode == 'restock' else 'Ajuste de stock'),
                    actor=request.user,
                )
            sync_low_stock_alerts([part])
            part.refresh_from_db()
        return JsonResponse({'part': serialize_part(part), 'summary': _inventory_summary()})
    except ValidationError as exc:
        return error_response(exc)


@require_GET
@api_permissions()
def spare_part_movements(request, part_id):
    if not is_administrator(request.user):
        return error_response('Solo los administradores pueden consultar el historial de movimientos.', status=403)
    part = get_object_or_404(SparePart.objects.select_related('category'), pk=part_id)
    rows = []
    for move in part.movements.select_related('actor')[:50]:
        actor_name = ''
        if move.actor:
            actor_name = move.actor.get_full_name() or move.actor.get_username()
        rows.append({
            'id': move.pk,
            'type': move.movement_type,
            'type_label': move.get_movement_type_display(),
            'delta': move.delta,
            'stock_after': move.stock_after,
            'note': move.note,
            'actor': actor_name,
            'created_at': move.created_at.isoformat(),
        })
    return JsonResponse({'part': serialize_part(part), 'movements': rows})
