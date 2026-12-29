from copy import copy
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import JsonResponse, Http404
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_GET, require_http_methods

from .authorization import api_permissions, can_edit_button, is_administrator
from .button_descriptions import TemplateReader, clean_color, clean_rows, effective_descriptions
from .maintenance import keep_approved_date, schedule_data, update_schedule
from .maintenance_assignments import assignment_changes, assignment_data
from .maintenance_defects import can_receive_repair, edit_defects, notify_defects
from .maintenance_reports import refresh_button_inboxes
from .models import DefectRepair, LatestMaintenance, Motor, PdfMarker
from .notification_recipients import recipient_catalog
from .pdf_views import error_response, json_body, marker_data
from .tenant_runtime import workspace
from .views import motor_data


@require_GET
@api_permissions()
def maintenance_assignment_options(request):
    if not is_administrator(request.user):
        return error_response('Solo un administrador puede asignar la mantención.', status=403)
    from . import shared_accounts
    shared_accounts.sync_accounts_best_effort()
    return JsonResponse(assignment_data(request.user))


@require_http_methods(['GET', 'POST'])
@api_permissions()
def button_details(request, kind, button_id):
    if kind not in ('pdf', 'dxf'):
        raise Http404
    model = PdfMarker if kind == 'pdf' else Motor
    name_field = 'label' if kind == 'pdf' else 'name'
    if request.method == 'POST':
        with transaction.atomic():
            button = get_object_or_404(model.objects.select_for_update(of=('self',)).select_related('plan', 'category'), pk=button_id)
            can_edit = can_edit_button(request.user, button)
            if not can_edit:
                return error_response('No tienes permiso para editar este botón.', status=403)
            catalog = recipient_catalog(workspace.get())
            with TemplateReader() as reader:
                rows = effective_descriptions(button, reader)
            previous = copy(button)
            try:
                data = json_body(request)
                name = data.get('name', getattr(button, name_field))
                limit = 120 if kind == 'pdf' else 255
                if not isinstance(name, str) or len(name.strip()) > limit:
                    raise ValidationError(f'El nombre puede tener hasta {limit} caracteres.')
                color = clean_color(data.get('color', button.button_color))
                enabled = data.get('show_description', button.show_description)
                if type(enabled) is not bool:
                    raise ValidationError('Indica si el botón mostrará su descripción.')
                maintenance = (update_schedule(button, data['maintenance'], request.user, category=button.category)
                               if 'maintenance' in data else {})
                maintenance.update({field: value for field, value in assignment_changes(data, request.user).items()
                                    if getattr(button, field) != value})
                if 'descriptions' in data:
                    rows = clean_rows(data['descriptions'], rows)
                    button.descriptions = rows
                if 'maintenance_defects' in data:
                    if 'maintenance_key' in maintenance and not button.maintenance_key:
                        button.maintenance_key = maintenance['maintenance_key']
                    button.maintenance_defects = edit_defects(data['maintenance_defects'], button, request.user, catalog)
                    if not button.maintenance_key and any(row.get('repair_id') for row in button.maintenance_defects):
                        button.maintenance_key = maintenance.setdefault('maintenance_key', uuid4())
                    previous_recipients = {row['key'].casefold(): row['recipient'] for row in previous.maintenance_defects}
                    if any(row['recipient'] and row['recipient'] not in catalog
                           and row['recipient'] != previous_recipients.get(row['key'].casefold())
                           for row in button.maintenance_defects):
                        raise ValidationError('Elige un usuario activo para recibir la alerta.')
                    if not button.plan.draft_of_id:
                        setattr(button, name_field, name.strip())
                        notify_defects([(button, previous.maintenance_defects)], request.user, catalog=catalog)
            except PermissionDenied as exc:
                return error_response(str(exc) or 'Solo un administrador puede asignar arreglos.', status=403)
            except ValidationError as exc:
                return error_response(exc)
            for field, value in maintenance.items():
                setattr(button, field, value)
            setattr(button, name_field, name.strip())
            button.button_color = color
            button.show_description = enabled
            fields = [name_field, 'button_color', 'descriptions', 'show_description', *maintenance]
            if 'maintenance_defects' in data:
                fields.append('maintenance_defects')
            button.save(update_fields=fields)
            if maintenance and not button.plan.draft_of_id:
                refresh_button_inboxes(button, previous)
    else:
        from . import shared_accounts
        shared_accounts.sync_accounts_best_effort()
        button = get_object_or_404(model.objects.select_related('plan', 'category'), pk=button_id)
        can_edit = can_edit_button(request.user, button)
        catalog = recipient_catalog(workspace.get()) if can_edit else {}
        with TemplateReader() as reader:
            rows = effective_descriptions(button, reader)
    latest = LatestMaintenance.objects.filter(pk=button.maintenance_key).values(
        'title', 'description', 'performed_on', 'used_parts').first() if button.maintenance_key else None
    if latest and not latest.get('used_parts'):
        latest.pop('used_parts', None)
    if latest and button.plan.draft_of_id:
        schedule = {name: getattr(button, name) for name in (
            'last_maintenance', 'next_maintenance', 'maintenance_interval', 'maintenance_unit')}
        keep_approved_date(schedule, latest['performed_on'])
        for field, value in schedule.items():
            setattr(button, field, value)
    result = {'name': getattr(button, name_field), 'color': button.button_color, 'can_edit': can_edit,
              'show_description': button.show_description, 'maintenance': schedule_data(button),
              'maintenance_required': button.maintenance_required,
              'descriptions': [{key: row[key] for key in ('id', 'key', 'value')} for row in (rows or [])]}
    result['latest_maintenance'] = latest
    result['maintenance_defects'] = [
        row if can_edit else {key: row[key] for key in ('key', 'value', 'urgency')}
        for row in button.maintenance_defects
    ]
    if can_edit:
        result['can_assign_repair'] = is_administrator(request.user)
        ids = [row['repair_id'] for row in button.maintenance_defects if row.get('repair_id')]
        result['locked_repairs'] = list(
            DefectRepair.objects.filter(pk__in=ids).exclude(status=DefectRepair.Status.DONE).values_list('pk', flat=True)
        )
        result['maintenance_assignment'] = assignment_data(request.user, button)
        result['defect_recipient_options'] = [{'value': key, 'label': label, 'can_repair': can_receive_repair(account)}
                                              for key, (account, label) in catalog.items()]
    if request.method == 'POST':
        result['button'] = marker_data(button) if kind == 'pdf' else motor_data(button)
    return JsonResponse(result)
