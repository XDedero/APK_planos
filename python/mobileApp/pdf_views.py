"""Authenticated PDF plans, manually placed markers and editable XLSX library."""

from io import BytesIO
from collections import OrderedDict
import hashlib
import json
import logging
import math
from pathlib import Path
from threading import Lock
from urllib.parse import urlencode

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from pypdf import PdfReader

from .access import api_permissions, capabilities, can_edit_workbook, visible_plans
from .authorization import can_export_workbook, workbook_plans
from .models import Motor, PdfMarker, PdfPlan, WorkbookDocument, SavedMotor
from .views import validate_excel
from .workbook_service import (document_sheets, edited_document, inspect_sheet_for_viewer,
                               positive_integer, read_cells, sheet_names_and_states)


logger = logging.getLogger(__name__)


def error_response(error, status=400):
    return JsonResponse({'error': ' '.join(error.messages) if isinstance(error, ValidationError) else str(error)}, status=status)


def unavailable_workbook():
    from .plan_workbook import WORKBOOK_UNAVAILABLE

    return error_response(WORKBOOK_UNAVAILABLE, status=503)


def json_body(request):
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeError) as exc:
        raise ValidationError('La solicitud debe contener datos JSON válidos.') from exc
    if not isinstance(data, dict):
        raise ValidationError('La solicitud debe contener un objeto JSON.')
    return data


_SOURCE_DIGEST_LOCK = Lock()
_SOURCE_DIGEST_CACHE = OrderedDict()


def _source_revision_for_plan(plan):
    base_state = getattr(plan, 'cloud_base_state', None)
    if isinstance(base_state, dict) and base_state.get('source'):
        return base_state['source']
    source_field = getattr(plan, 'source', None)
    source_name = getattr(source_field, 'name', '') or ''
    if not source_name:
        return ''
    cache_key = (source_name, getattr(plan, 'size', 0))
    with _SOURCE_DIGEST_LOCK:
        cached = _SOURCE_DIGEST_CACHE.get(cache_key)
        if cached is not None:
            _SOURCE_DIGEST_CACHE.move_to_end(cache_key)
            return cached
    digest = ''
    try:
        from .project_service import open_plan_source
        with open_plan_source('pdf', plan) as stream:
            sha = hashlib.sha256()
            while chunk := stream.read(256 * 1024):
                sha.update(chunk)
            digest = sha.hexdigest()
    except (OSError, ValidationError):
        digest = ''
    if digest:
        with _SOURCE_DIGEST_LOCK:
            _SOURCE_DIGEST_CACHE[cache_key] = digest
            while len(_SOURCE_DIGEST_CACHE) > 64:
                _SOURCE_DIGEST_CACHE.popitem(last=False)
    return digest


def workbook_data(document, *, sheets=True, user=None, sheet_name=None, context=None,
                  preferred_sheet=None, include_initial_tile=False, sheet_revisions=None):
    from .xlsx_package import sheet_revisions_for_document
    if document.plan_mode == 'source':
        context = 'button-source'
        preferred_sheet = preferred_sheet or sheet_name
        sheet_name = None
    plans = workbook_plans(document) if user is not None else []
    snapshot = bool(user is not None and SavedMotor.objects.filter(workbook_id=document.pk).exists())
    revs = sheet_revisions
    target_sheet = sheet_name or preferred_sheet
    if revs is None and (sheets or (document.plan_mode != 'source' and target_sheet)):
        revs = sheet_revisions_for_document(document) if document.plan_mode != 'source' else {}
    result = {
        'id': document.pk, 'name': document.name, 'revision': document.revision,
        'is_draft': any(plan.draft_of_id for plan in plans),
        'metadata_url': reverse('workbook_metadata', args=[document.pk]),
        'cells_url': reverse('workbook_cells', args=[document.pk]),
        'save_url': reverse('workbook_save', args=[document.pk]),
        'download_url': reverse('workbook_download', args=[document.pk]),
        'csv_url': reverse('workbook_csv', args=[document.pk]),
        'can_edit': bool(user is not None and not snapshot and can_edit_workbook(user, document, plans=plans)),
        'can_export': bool(user is not None and can_export_workbook(user, plans)),
        'is_motor': bool(document.is_motor or (document.plan_mode and sheet_name and context != 'listing')),
        'is_piece': bool(context != 'listing' and (document.is_motor or document.plan_mode == 'source' or sheet_name)),
    }
    if target_sheet and document.plan_mode != 'source' and isinstance(revs, dict) and target_sheet in revs:
        result['sheet_revision'] = revs[target_sheet]
    raw = None
    bundle = None
    focused_name = None
    if sheets:
        raw = bytes(document.content)
        entries = sheet_names_and_states(raw)
        if document.plan_mode and context == 'listing':
            names = set(document.plan_sheets.filter(is_listing=True).values_list('name', flat=True))
            allowed_entries = [(name, state) for name, state in entries if name in names]
        elif document.plan_mode and sheet_name:
            allowed_entries = [(name, state) for name, state in entries if name == sheet_name]
        else:
            allowed_entries = entries
        by_name = {name: (name, state) for name, state in allowed_entries}
        if preferred_sheet and preferred_sheet in by_name:
            focused_name, focused_state = by_name[preferred_sheet]
        elif sheet_name and sheet_name in by_name:
            focused_name, focused_state = by_name[sheet_name]
        else:
            visible = next(((name, state) for name, state in allowed_entries if state not in ('hidden', 'veryHidden')), None)
            focused_name, focused_state = visible or (allowed_entries[0] if allowed_entries else (None, None))
        is_plan_motor = bool(user is not None and document.plan_mode and sheet_name and context != 'listing')
        is_standalone_motor = bool(user is not None and not document.plan_mode and document.is_motor and len(entries) == 1)
        need_motor_inspect = bool(focused_name and (is_plan_motor or is_standalone_motor))
        if focused_name:
            bundle = inspect_sheet_for_viewer(
                raw, focused_name, original_state=focused_state,
                include_initial_tile=include_initial_tile, inspect_motor_data=need_motor_inspect,
            )
            result['sheets'] = [
                bundle['sheet'] if name == focused_name else {
                    'name': name, 'rows': 1, 'columns': 1, 'layout_pending': True,
                    **({'state': state} if state != 'visible' else {}),
                }
                for name, state in allowed_entries
            ]
            if include_initial_tile and bundle.get('initial_tile') is not None:
                result['initial_tile'] = bundle['initial_tile']
        else:
            result['sheets'] = []
    if sheet_name:
        result['preferred_sheet'] = sheet_name
        result['metadata_url'] += '?' + urlencode({'sheet': sheet_name, 'context': context or 'motor'})
    elif preferred_sheet:
        result['preferred_sheet'] = preferred_sheet
        params = {'preferred_sheet': preferred_sheet}
        if context:
            params['context'] = context
        result['metadata_url'] += '?' + urlencode(params)
    result['plan_mode'] = document.plan_mode
    if context:
        result['context'] = context
    if user is not None:
        from .xlsx_package import read_sheet_origins
        content_bytes = raw if raw is not None else document.content
        origins = read_sheet_origins(content_bytes)
        if origins:
            records = {str(record.uuid):record for record in SavedMotor.objects.filter(uuid__in=origins.values())}
            result['piece_registrations'] = {name:{'registered':True, 'is_motor':True, 'name':records[str(identifier)].name}
                for name, identifier in origins.items() if str(identifier) in records}
        from .motor_service import registration_data
        try:
            if document.plan_mode and sheet_name and context != 'listing':
                row = document.plan_sheets.filter(name=sheet_name).first()
                if row and row.is_listing:
                    result['motor_registration'] = {'is_motor': False, 'can_register': False}
                elif bundle is not None and bundle.get('motor_fingerprint') is not None and focused_name == sheet_name:
                    fingerprint = bundle['motor_fingerprint']
                    filled = bool(bundle['motor_filled'])
                    data_fp = bundle['data_fingerprint']
                    saved = SavedMotor.objects.filter(uuid=row.origin_uuid).first() if (row and row.origin_uuid) else None
                    if saved is None:
                        saved = SavedMotor.objects.filter(fingerprint=fingerprint).first()
                    if saved is None and filled and data_fp:
                        saved = SavedMotor.objects.filter(data_fingerprint=data_fp).first()
                    result['motor_registration'] = {
                        'is_motor': True, 'registered': bool(saved),
                        'saved_motor_id': saved.pk if saved else None,
                        'name': saved.name if saved else None, 'has_data': filled,
                        'can_register': bool(not saved and filled),
                    }
                else:
                    from .plan_workbook import selected_motor_document, known_sheet
                    result['motor_registration'] = registration_data(selected_motor_document(document, sheet_name), inspect=True)
                    if not result['motor_registration'].get('registered') and result['motor_registration'].get('has_data'):
                        record = known_sheet(content_bytes, sheet_name)
                        if record:
                            result['motor_registration'].update(registered=True, saved_motor_id=record.pk, name=record.name, can_register=False)
            elif not document.plan_mode and document.is_motor and bundle is not None and bundle.get('motor_fingerprint') is not None:
                result['motor_registration'] = registration_data(
                    document, inspect=True, fingerprint=bundle['motor_fingerprint'], filled=bundle['motor_filled'],
                )
            else:
                result['motor_registration'] = registration_data(document, inspect=True)
        except ValidationError:
            result['motor_registration'] = {'is_motor': False, 'can_register': False}
    return result


def marker_data(marker, *, plan_workbook=None, plan_sheet_names=None, plan_sheet_revisions=None):
    from .maintenance import schedule_data
    from .plan_workbook import resolve_button_workbook, source_workbook_data

    assign_url = reverse('assign_marker_workbook', args=[marker.pk])
    document, sheet_name, is_source = resolve_button_workbook(
        marker, plan_workbook=plan_workbook, plan_sheet_names=plan_sheet_names,
    )
    if is_source:
        workbook = source_workbook_data(marker, assign_url)
    elif document is not None:
        revs = plan_sheet_revisions if (plan_workbook is not None and document.pk == plan_workbook.pk) else None
        workbook = workbook_data(document, sheets=False, sheet_name=sheet_name, sheet_revisions=revs)
    else:
        workbook = None
    return {
        'id': marker.pk, 'page': marker.page, 'x': marker.x, 'y': marker.y, 'label': marker.label,
        'sector_id': marker.sector_id,
        'button_color': marker.button_color, 'show_description': marker.show_description,
        'maintenance': schedule_data(marker),
        'maintenance_required': marker.maintenance_required,
        'has_maintenance_defects': bool(marker.maintenance_defects),
        'has_unscheduled_maintenance_result': marker.has_unscheduled_maintenance_result,
        'details_url': reverse('button_details', args=['pdf', marker.pk]),
        '_plan_button': True,
        'sheet_name': marker.sheet_name if is_source else (sheet_name or marker.sheet_name),
        'category_id': marker.category_id,
        'category_name': marker.category.name if marker.category_id else '',
        'has_area': bool(marker.has_area),
        'area_shape': marker.area_shape,
        'button_scale': marker.button_scale,
        'area_radius_x': marker.area_radius_x,
        'area_radius_y': marker.area_radius_y,
        'area_color': marker.area_color or 'rgba(59, 130, 246, 0.25)',
        'source_sheet': marker.source_sheet,
        'workbook': workbook,
        'update_url': reverse('update_marker', args=[marker.pk]),
        'delete_url': reverse('delete_marker', args=[marker.pk]),
        'assign_url': assign_url,
    }


def pdf_data(plan, *, detail=True):
    from .xlsx_package import sheet_revisions_for_document
    document = plan.workbook if plan.workbook_id else None
    result = {
        'id': plan.pk, 'name': plan.name, 'size': plan.size, 'date': plan.imported_at.isoformat(),
        'pages': plan.pages, 'page_count': len(plan.pages),
        'detail_url': reverse('detail_pdf', args=[plan.pk]),
        'source_url': reverse('source_pdf', args=[plan.pk]),
        'source_revision': _source_revision_for_plan(plan),
        'markers_url': reverse('create_marker', args=[plan.pk]),
        'update_url': reverse('update_pdf_plan', args=[plan.pk]),
        'delete_url': reverse('delete_pdf_plan', args=[plan.pk]),
    }
    from .project_views import project_plan_data
    result.update(project_plan_data('pdf', plan, document, detail=detail))
    if detail:
        plan_sheet_names = (
            {row['name'] for row in result.get('sheet_options', []) if not row.get('is_listing')}
            if document is not None and not result.get('workbook_error') else None
        )
        plan_sheet_revisions = (
            sheet_revisions_for_document(document)
            if document is not None and not result.get('workbook_error') else {}
        )
        result['sheet_revisions'] = plan_sheet_revisions
        result['markers'] = [
            marker_data(marker, plan_workbook=document, plan_sheet_names=plan_sheet_names, plan_sheet_revisions=plan_sheet_revisions)
            for marker in plan.markers.select_related('workbook', 'category', 'source_workbook').defer('workbook__content', 'source_workbook__content')
        ]
    return result


@require_GET
@api_permissions()
def list_pdf_plans(request):
    from .authorization import prefetch_plan_edit_keys
    from .project_views import plan_listing
    prefetch_plan_edit_keys(request.user)
    plans = visible_plans(request.user, plan_listing(PdfPlan.objects.order_by('-imported_at')))
    return JsonResponse({'plans': [{**pdf_data(plan, detail=False), 'permissions': capabilities(request.user, plan)}
                                  for plan in plans]})


def _safe_upload_name(raw_name):
    name = str(raw_name or 'archivo').strip()
    if len(name) <= 255:
        return name
    stem = Path(name).stem
    suffix = Path(name).suffix[:32]
    return (stem[:255 - len(suffix)] + suffix)[:255]


@require_POST
@api_permissions()
def import_pdf(request):
    upload = request.FILES.get('file')
    if not upload:
        return error_response('Seleccione un archivo .pdf.')
    try:
        if Path(upload.name).suffix.lower() != '.pdf':
            raise ValidationError('Solo se admiten archivos .pdf.')
        if not upload.size or upload.size > settings.PLAN_UPLOAD_MAX_BYTES:
            raise ValidationError('El PDF debe tener contenido y pesar como máximo 20 MB.')
        content = upload.read()
        if not content.startswith(b'%PDF-'):
            raise ValidationError('El archivo no es un PDF válido.')
        reader = PdfReader(BytesIO(content), strict=False)
        if reader.is_encrypted:
            raise ValidationError('Seleccione un PDF sin contraseña.')
        if not 1 <= len(reader.pages) <= 1000:
            raise ValidationError('El PDF debe contener entre 1 y 1.000 páginas.')
        pages = []
        for page in reader.pages:
            width, height = float(page.cropbox.width), float(page.cropbox.height)
            if not all(math.isfinite(value) and value > 0 for value in (width, height)):
                raise ValidationError('El PDF contiene una página con dimensiones no válidas.')
            if int(page.rotation or 0) % 180:
                width, height = height, width
            pages.append({'width': width, 'height': height})
    except ValidationError as exc:
        return error_response(exc)
    except Exception:
        return error_response('El archivo no es un PDF válido o está dañado.')
    finally:
        upload.seek(0)
    from .cloud_projects import CloudUnavailable
    from .models import LivePlanState
    from .project_views import persist_project

    safe_name = _safe_upload_name(upload.name)
    plan = PdfPlan(name=safe_name, size=upload.size, imported_by=request.user,
                   owner_username=request.user.get_username(), pages=pages, auto_save=True)
    publish = capabilities(request.user)['can_save_pdf_plan']
    try:
        with transaction.atomic():
            plan.source.save(safe_name, upload, save=False)
            plan.save()
            LivePlanState.objects.get_or_create(pdf_plan=plan, defaults={'revision': 1, 'archived_revision': 1})
            if publish:
                persist_project('pdf', plan, request.user, live=True)
    except (CloudUnavailable, OSError):
        if plan.source:
            try:
                plan.source.delete(save=False)
            except Exception:
                pass
        return error_response('No se pudo almacenar el PDF en este momento. Intente nuevamente.', status=503)
    except Exception:
        if plan.source:
            try:
                plan.source.delete(save=False)
            except Exception:
                pass
        raise
    return JsonResponse(pdf_data(plan), status=201)


@require_GET
@api_permissions()
def detail_pdf(request, plan_id):
    plan = get_object_or_404(PdfPlan, pk=plan_id)
    if not plan.draft_of_id and not plan.auto_save:
        plan.auto_save = True
        PdfPlan.objects.filter(pk=plan.pk, auto_save=False).update(auto_save=True)
    return JsonResponse(pdf_data(plan))


@require_GET
@api_permissions()
def source_pdf(request, plan_id):
    plan = get_object_or_404(PdfPlan, pk=plan_id)
    from .project_service import open_plan_source
    try:
        source = open_plan_source('pdf', plan)
    except ValidationError as exc:
        return error_response(exc, status=404)
    except OSError:
        return error_response('No se pudo descargar el PDF en este momento. Intente nuevamente.', status=503)
    response = FileResponse(source, content_type='application/pdf', filename=plan.name)
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def validated_marker(plan, data, *, partial=False):
    values = {}
    for key in ('page', 'x', 'y'):
        if key not in data and partial:
            continue
        value = data.get(key)
        if key == 'page':
            values[key] = positive_integer(value, 'Página', len(plan.pages))
        elif type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
            raise ValidationError('Las coordenadas del botón deben estar entre 0 y 1.')
        else:
            values[key] = value
    if 'label' in data:
        if not isinstance(data['label'], str) or len(data['label']) > 120:
            raise ValidationError('El nombre del botón debe tener como máximo 120 caracteres.')
        values['label'] = data['label'].strip()
    if 'has_area' in data:
        values['has_area'] = bool(data['has_area'])
    if 'area_radius_x' in data:
        rx = data['area_radius_x']
        if rx is not None and rx != '':
            if type(rx) not in (int, float) or not math.isfinite(rx) or not 0 < rx <= 1:
                raise ValidationError('El radio horizontal debe ser un número entre 0 y 1.')
            values['area_radius_x'] = float(rx)
        else:
            values['area_radius_x'] = None
    if 'area_radius_y' in data:
        ry = data['area_radius_y']
        if ry is not None and ry != '':
            if type(ry) not in (int, float) or not math.isfinite(ry) or not 0 < ry <= 1:
                raise ValidationError('El radio vertical debe ser un número entre 0 y 1.')
            values['area_radius_y'] = float(ry)
        else:
            values['area_radius_y'] = None
    if 'area_color' in data:
        if data['area_color'] and isinstance(data['area_color'], str):
            values['area_color'] = data['area_color'][:50]
        else:
            values['area_color'] = 'rgba(59, 130, 246, 0.25)'
    return values


@require_POST
@api_permissions(allow_add=True)
def create_marker(request, plan_id):
    from .maintenance import new_schedule
    from .plan_drafts import lock_plan_for_button_creation
    from .plan_workbook import initialize_button, new_button_options, WorkbookConflict
    from .sectors import SectorPermissionDenied, check_sector_permission, validate_button_sector

    try:
        with transaction.atomic():
            plan = lock_plan_for_button_creation(PdfPlan.objects.all(), plan_id)
            values, category, origin, upload = new_button_options(request, plan)
            data = validated_marker(plan, values)
            check_sector_permission(request.user, plan, values.get('sector_id'))
            sector_id = validate_button_sector(plan, values.get('sector_id'), data['page'], (data['x'], data['y']))
            marker = PdfMarker.objects.create(plan=plan, category=category, show_description=values.get('show_description', False),
                button_color=values['button_color'], descriptions=values.get('descriptions'), sector_id=sector_id,
                **data, **new_schedule(values, request.user, category))
            initialize_button(marker, request.user, origin, upload)
            if marker.maintenance_key and not plan.draft_of_id:
                from .maintenance_reports import refresh_button_inboxes
                refresh_button_inboxes(marker, created=True)
    except SectorPermissionDenied as exc:
        return error_response(exc, status=403)
    except PermissionError as exc:
        return error_response(exc, status=403)
    except ValidationError as exc:
        return error_response(exc, status=409 if isinstance(exc, WorkbookConflict) else 400)
    return JsonResponse({'marker': marker_data(marker)}, status=201)


@require_POST
@api_permissions()
def update_marker(request, marker_id):
    from .sectors import validate_button_sector

    try:
        data = json_body(request)
    except ValidationError as exc:
        return error_response(exc)
    placing = any(key in data for key in ('page', 'x', 'y', 'sector_id'))
    marker = get_object_or_404(PdfMarker.objects.select_related('plan', 'workbook'), pk=marker_id)
    try:
        with transaction.atomic():
            plan = marker.plan
            if placing:
                plan = get_object_or_404(PdfPlan.objects.select_for_update(), pk=marker.plan_id)
                marker = get_object_or_404(
                    PdfMarker.objects.select_for_update(of=('self',)).select_related('plan', 'workbook'),
                    pk=marker.pk,
                )
            values = validated_marker(plan, data, partial=True)
            if placing:
                sector_id = data.get('sector_id', marker.sector_id)
                if 'sector_id' in data and sector_id is None:
                    sector_id = ''
                values['sector_id'] = validate_button_sector(plan, sector_id, values.get('page', marker.page),
                                                             (values.get('x', marker.x), values.get('y', marker.y)))
            if 'workbook_id' in data:
                from .plan_workbook import assign_marker
                assign_marker(marker, request.user, {'blank': True} if data['workbook_id'] is None else {'workbook_id': data['workbook_id']})
            for key, value in values.items():
                setattr(marker, key, value)
            if values:
                marker.save(update_fields=list(values))
    except PermissionError as exc:
        return error_response(exc, status=403)
    except ValidationError as exc:
        return error_response(exc)
    return JsonResponse({'marker': marker_data(marker)})


@require_POST
@api_permissions()
@transaction.atomic
def delete_marker(request, marker_id):
    marker = get_object_or_404(PdfMarker.objects.select_for_update().select_related('plan'), pk=marker_id)
    if not capabilities(request.user, marker.plan)['can_delete_pdf_marker']:
        return error_response('No tiene permiso para eliminar botones de este plano.', status=403)
    from .maintenance_reports import archive_deleted_button
    archive_deleted_button(marker)
    marker.delete()
    return JsonResponse({'deleted': True})


@require_GET
@api_permissions()
def list_workbooks(request):
    return JsonResponse({
        'workbooks': [workbook_data(document, sheets=False) for document in WorkbookDocument.objects.filter(is_motor=False, plan_mode='').defer('content').order_by('-updated_at')],
        'motors': [
            {'source_motor_id': motor.pk, 'name': motor.excel_name, 'sheets': motor.excel_sheets}
            for motor in Motor.objects.exclude(excel='').filter(workbook__isnull=True).order_by('id')
        ],
    })


def uploaded_document(upload, user):
    validate_excel(upload)
    from .workbook_service import sanitize_col_level
    content = sanitize_col_level(upload.read())
    return WorkbookDocument.objects.create(name=_safe_upload_name(upload.name), content=content, updated_by=user)


@require_POST
@api_permissions()
def upload_workbook(request):
    upload = request.FILES.get('file')
    if not upload:
        return error_response('Seleccione un archivo .xlsx.')
    try:
        with transaction.atomic():
            document = uploaded_document(upload, request.user)
            payload = workbook_data(document)
    except ValidationError as exc:
        return error_response(exc)
    return JsonResponse({'workbook': payload}, status=201)


@require_POST
@api_permissions()
def convert_xls(request):
    from .xls_converter import xls_to_xlsx

    upload = request.FILES.get('file')
    if not upload:
        return error_response('Seleccione un archivo .xls.')
    try:
        converted = xls_to_xlsx(upload)
    except ValidationError as exc:
        return error_response(exc)
    return HttpResponse(
        converted,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )


@require_POST
@api_permissions()
def stage_button_upload(request):
    from pathlib import Path
    from .button_import import inspect_button_file, save_staged_upload

    upload = request.FILES.get('file')
    if not upload:
        return error_response('Seleccione un archivo Excel, OpenDocument o CSV.')
    try:
        content, chosen, sheets = inspect_button_file(
            upload, request.POST.get('source_sheet'), allow_default=True, flatten_formulas=True, return_sheets=True,
        )
        name = upload.name if upload.name.lower().endswith('.xlsx') else Path(upload.name).stem + '.xlsx'
        staged_id = save_staged_upload(request.user, name[:255], content, chosen, sheets)
    except ValidationError as exc:
        return error_response(exc)
    return JsonResponse({
        'staged_file_id': staged_id,
        'staged_id': staged_id,
        'name': name[:255],
        'source_sheet': chosen,
        'sheets': sheets,
        'size': len(content),
    }, status=201)


@require_POST
@api_permissions()
def assign_marker_workbook(request, marker_id):
    from .plan_workbook import marker_assignment, WorkbookConflict, workspace_data
    marker = get_object_or_404(PdfMarker.objects.select_related('plan'), pk=marker_id)
    try:
        preview = marker_assignment(request, marker)
        if preview is not None:
            return JsonResponse(preview)
        return JsonResponse({'marker': marker_data(marker), **workspace_data(marker.plan, request.user)})
    except PermissionError as exc:
        return error_response(exc, status=403)
    except ValidationError as exc:
        return error_response(exc, status=409 if isinstance(exc, WorkbookConflict) else 400)


@require_GET
@api_permissions()
def workbook_metadata(request, workbook_id):
    document = get_object_or_404(WorkbookDocument, pk=workbook_id)
    try:
        layout_sheet = request.GET.get('layout_sheet')
        if layout_sheet:
            context = request.GET.get('context')
            requested_sheet = request.GET.get('sheet')
            if document.plan_mode and document.plan_mode != 'source':
                if context == 'listing' and not document.plan_sheets.filter(name=layout_sheet, is_listing=True).exists():
                    raise ValidationError('La hoja solicitada no existe.')
                if requested_sheet and requested_sheet != layout_sheet:
                    raise ValidationError('La hoja solicitada no existe.')
            raw = bytes(document.content)
            state = dict(sheet_names_and_states(raw)).get(layout_sheet, 'visible')
            bundle = inspect_sheet_for_viewer(raw, layout_sheet, original_state=state, include_initial_tile=True)
            from .xlsx_package import sheet_revisions_for_document
            return JsonResponse({
                'sheet': bundle['sheet'],
                'initial_tile': bundle['initial_tile'],
                'revision': document.revision,
                'sheet_revision': sheet_revisions_for_document(document).get(layout_sheet, ''),
            })
        return JsonResponse(workbook_data(
            document, user=request.user, sheet_name=request.GET.get('sheet'),
            context=request.GET.get('context'), preferred_sheet=request.GET.get('preferred_sheet'),
            include_initial_tile=True,
        ))
    except OSError:
        return unavailable_workbook()
    except ValidationError as exc:
        return error_response(exc)


@require_GET
@api_permissions()
def workbook_cells(request, workbook_id):
    document = get_object_or_404(WorkbookDocument, pk=workbook_id)
    try:
        numbers = {}
        for key, default in [('row', 1), ('col', 1), ('rows', 50), ('cols', 20)]:
            value = request.GET.get(key, default)
            try:
                numbers[key] = int(value)
            except (ValueError, TypeError):
                raise ValidationError('El rango de celdas no es válido.')
        result = read_cells(document.content, request.GET.get('sheet', ''), **numbers)
    except OSError:
        return unavailable_workbook()
    except ValidationError as exc:
        return error_response(exc)
    result['revision'] = document.revision
    return JsonResponse(result, json_dumps_params={'ensure_ascii': False})


@require_POST
@api_permissions()
def workbook_save(request, workbook_id):
    from .authorization import workbook_plans
    initial_doc = get_object_or_404(WorkbookDocument, pk=workbook_id)
    plans = workbook_plans(initial_doc)
    if not capabilities(request.user, plans[0] if plans else None)['can_change_excel']:
        return error_response('No tiene permiso para modificar el contenido del Excel.', status=403)
    try:
        data = json_body(request)
        revision = positive_integer(data.get('revision'), 'Versión del Excel')
        edits, operations = data.get('edits', []), data.get('operations', [])
        document = None
        for attempt in range(2):
            # Read/transform outside the transaction; the conditional UPDATE prevents
            # stale writes even on SQLite, whose SELECT FOR UPDATE is a no-op.
            document = initial_doc if attempt == 0 else get_object_or_404(WorkbookDocument, pk=workbook_id)
            if SavedMotor.objects.filter(workbook_id=document.pk).exists():
                return error_response('Los motores guardados son registros originales. Asigne una copia a un botón para editar sus datos.', status=403)
            rebase = document.revision != revision
            if rebase:
                has_valid_edits = isinstance(edits, list) and all(isinstance(edit, dict) and 'previous' in edit for edit in edits)
                has_ops = isinstance(operations, list) and bool(operations)
                if not has_valid_edits or (not edits and not has_ops):
                    return error_response('Otro usuario modificó este Excel. Recargue el libro antes de guardar.', status=409)
                if has_ops:
                    from .xlsx_package import sheet_names as workbook_sheet_names
                    existing_sheets = set(workbook_sheet_names(document.content))
                    if not all(isinstance(op, dict) and op.get('sheet') in existing_sheets for op in operations):
                        return error_response('Otro usuario modificó este Excel. Recargue el libro antes de guardar.', status=409)
                revision = document.revision
            content, _ = edited_document(document.content, edits, operations, compare_previous=rebase, include_sheets=False)
            from .plan_workbook import MAX_WORKBOOK_BYTES
            limit = MAX_WORKBOOK_BYTES if document.plan_mode else settings.PLAN_UPLOAD_MAX_BYTES
            if len(content) > limit:
                return error_response('El Excel modificado supera el tamaño máximo permitido.')
            with transaction.atomic():
                if 'offline_draft' in data:
                    from .plan_drafts import offline_draft_for
                    offline_draft_for(request.user, data['offline_draft'], document=document)
                changed = WorkbookDocument.objects.filter(pk=workbook_id, revision=revision).update(
                    content=content, revision=revision + 1, updated_by=request.user, updated_at=timezone.now(),
                )
                if not changed:
                    if attempt == 0:
                        continue
                    return error_response('Otro usuario modificó este Excel. Recargue el libro antes de guardar.', status=409)
                from .button_descriptions import refresh_linked_descriptions
                document.content, document.revision = content, revision + 1
                refresh_linked_descriptions(document)
            break
        document.refresh_from_db()
        try:
            from .terminal_monitor import on_workbook_saved
            on_workbook_saved(WorkbookDocument, document, created=False)
        except Exception:
            pass
        save_context = data.get('context')
        target_sheet = None if save_context == 'plan' else data.get('sheet')
        result = workbook_data(
            document, user=request.user, sheet_name=target_sheet,
            context=save_context, preferred_sheet=data.get('sheet'),
            include_initial_tile=True,
        )
        return JsonResponse(result)
    except OSError:
        return unavailable_workbook()
    except ValidationError as exc:
        return error_response(exc, status=409 if getattr(exc, 'code', '') == 'draft_conflict' else 400)


@require_GET
@api_permissions()
def workbook_download(request, workbook_id):
    from .file_content import open_content
    document = get_object_or_404(WorkbookDocument, pk=workbook_id)
    try:
        stream = open_content(document.__dict__['content'])
    except OSError:
        return unavailable_workbook()
    response = FileResponse(
        stream, as_attachment=True, filename=document.name,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['X-Reloncavi-Workbook-Revision'] = str(document.revision)
    return response


@require_POST
@api_permissions()
def update_pdf_plan(request, plan_id):
    if not capabilities(request.user)['can_change_pdf_plan']:
        return error_response('No tiene permiso para modificar este plano.', status=403)
    plan = get_object_or_404(PdfPlan, pk=plan_id)
    try:
        name = json_body(request).get('name')
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 255:
            raise ValidationError('Ingrese un nombre de hasta 255 caracteres.')
    except ValidationError as exc:
        return error_response(exc)
    plan.name = name.strip()
    plan.save(update_fields=['name'])
    return JsonResponse(pdf_data(plan))


def _delete_stored_source(storage, name):
    if not name:
        return
    try:
        storage.delete(name)
    except OSError:
        logger.warning('No se pudo eliminar el archivo PDF %s del almacenamiento.', name)


@require_POST
@api_permissions()
def delete_pdf_plan(request, plan_id):
    from .authorization import can_delete_plan
    from .project_views import permanently_delete_plan_records
    plan = get_object_or_404(PdfPlan, pk=plan_id)
    if not can_delete_plan(request.user, plan):
        return error_response('Solo el administrador principal o los usuarios autorizados pueden eliminar planos.', status=403)
    with transaction.atomic():
        permanently_delete_plan_records([plan])
    return JsonResponse({'deleted': True})
