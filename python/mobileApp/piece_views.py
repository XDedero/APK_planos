"""Named pieces are selected-sheet snapshots shared through piezas.xlsx."""

from io import BytesIO
from pathlib import Path
import re
from django.conf import settings
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from .access import api_permissions, can_edit_workbook, capabilities
from .authorization import can_edit_plan_fully, prefetch_plan_edit_keys, workbook_plans
from .cloud_projects import CloudUnavailable
from .models import PdfPlan, Plan, SavedPiece, PieceDeletion, WorkbookDocument
from .motor_service import inspect_motor, known_motor, motor_name, read_origin, stamp_origin
from .pdf_views import error_response, json_body, workbook_data
from .workbook_service import positive_integer


class RegistrationConflict(Exception):
    pass


@require_GET
@api_permissions()
def piece_categories(request):
    from .models import ButtonCategory
    if getattr(settings, 'PLANOS_ANDROID', False) and request.user.is_staff:
        from android_runtime.hooks import refresh_directory
        refresh_directory()
    return JsonResponse({'categories':list(ButtonCategory.objects.values('id','name'))})


def saved_piece_data(record):
    return {
        'category_id': str(record.category_id) if record.category_id else None,
        'category_name': record.category.name if record.category_id else '',
        'cloud_status': record.cloud_status, 'cloud_sheet': record.cloud_sheet,
        'id': record.pk, 'uuid': str(record.uuid), 'name': record.name,
        'date': record.created_at.isoformat(), 'workbook': workbook_data(record.workbook, sheets=False),
        'edit_url':reverse('edit_piece', args=[record.pk]), 'update_url':reverse('update_piece', args=[record.pk]),
        'delete_url':reverse('delete_piece', args=[record.pk]),
    }


def _safe_piece_filename(name):
    return (re.sub(r'[\\/:*?"<>|\x00-\x1f]+', '-', str(name or '')).strip(' .') or 'Pieza')[:240] + '.xlsx'


def _cleanup_doc_ref(ref):
    if isinstance(ref, str) and ref:
        from .piece_service import _cleanup_replaced_ref
        transaction.on_commit(lambda r=ref: _cleanup_replaced_ref(r))


@require_GET
@api_permissions()
def saved_pieces(request):
    from .terminal_monitor import is_monitor_enabled
    cloud_error = ''
    android = getattr(settings, 'PLANOS_ANDROID', False)
    if android or is_monitor_enabled():
        from .piece_service import refresh_catalog, queue_catalog_sync
        try:
            refresh_catalog()
            if not android and (SavedPiece.objects.exclude(cloud_status='synced').exists() or PieceDeletion.objects.filter(synced=False).exists()):
                queue_catalog_sync()
        except Exception:
            cloud_error = 'No se pudo actualizar el catálogo de la nube. Se muestran las piezas de este dispositivo.'
    query = ' '.join(request.GET.get('q', '').split())[:120]
    records = SavedPiece.objects.select_related('workbook', 'category').defer('workbook__content')
    if query:
        uuid_prefix = r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}:'
        folded = query.casefold()
        records = records.filter(
            Q(name_key__regex=uuid_prefix + r'.*' + re.escape(folded))
            | (~Q(name_key__regex=uuid_prefix) & Q(name_key__contains=folded))
            | Q(category__name__icontains=query)
        )
    try:
        offset = int(request.GET.get('offset', 0))
        if offset < 0:
            raise ValueError
    except (ValueError, TypeError):
        return error_response('El rango de piezas no es válido.')
    total = records.count()
    from .models import ButtonCategory
    return JsonResponse({'motors' if request.path.startswith('/api/motor-library/') else 'pieces': [saved_piece_data(record) for record in records[offset:offset+100]], 'total': total, 'cloud_error':cloud_error,
        'pending_deletions':0 if android else PieceDeletion.objects.filter(synced=False).count(),
        'can_manage':capabilities(request.user)['can_change_excel'],
        'categories':list(ButtonCategory.objects.values('id','name')), 'next_offset': offset+100 if offset+100 < total else None})


@require_GET
@api_permissions()
def piece_source_plans(request):
    prefetch_plan_edit_keys(request.user)
    plans = []
    for kind, model in (('pdf', PdfPlan), ('dxf', Plan)):
        for plan in published_piece_sources(model):
            if can_edit_plan_fully(request.user, plan):
                plans.append({'id': plan.pk, 'name': plan.name, 'kind': kind,
                              'buttons_url': reverse('piece_source_buttons', args=[kind, plan.pk])})
    return JsonResponse({'plans': sorted(plans, key=lambda plan: plan['name'].casefold())})


def published_piece_sources(model):
    published = Q(saved_project__isnull=False)
    fields = ['name', 'draft_of_id', 'owner_username', 'imported_by_id', 'cloud_key', 'sectors']
    if model is PdfPlan:
        published |= ~Q(cloud_origin='')
        fields.append('cloud_origin')
    return model.objects.filter(published, draft_of__isnull=True).only(*fields)


def piece_source_plan(user, kind, plan_id):
    from .project_service import plan_model

    model = plan_model(kind)
    plan = get_object_or_404(published_piece_sources(model), pk=plan_id)
    return plan if can_edit_plan_fully(user, plan) else None


def button_workbook(button):
    from .plan_workbook import resolve_button_workbook

    document, sheet, _ = resolve_button_workbook(button)
    return document, sheet


@require_GET
@api_permissions()
def piece_source_buttons(request, kind, plan_id):
    from .plan_workbook import markers

    try:
        plan = piece_source_plan(request.user, kind, plan_id)
    except ValidationError as exc:
        return error_response(exc)
    if plan is None:
        return error_response('Necesitas edición total en el plano para guardar sus fichas como piezas.', 403)
    buttons = markers(plan).select_related('workbook', 'source_workbook').defer('workbook__content', 'source_workbook__content').order_by('pk')
    return JsonResponse({'buttons': [
        {'id': button.pk, 'number': number, 'name': (button.label if kind == 'pdf' else button.name).strip() or f'Botón {number}',
         'page': button.page if kind == 'pdf' else None, 'category_id': str(button.category_id) if button.category_id else None}
        for number, button in enumerate(buttons, 1)
        if button_workbook(button)[0] is not None or (kind == 'dxf' and button.excel)
    ]})


def plan_button_document(user, kind, plan_id, button_id):
    from .motor_service import single_sheet
    from .plan_workbook import markers
    from .xlsx_package import read_sheet_origins, sheet_names

    plan = piece_source_plan(user, kind, plan_id)
    if plan is None:
        return None
    button = get_object_or_404(markers(plan).select_related('workbook', 'source_workbook'), pk=button_id)
    document, name = button_workbook(button)
    if document is not None:
        content = bytes(document.content)
    elif kind == 'dxf' and button.excel:
        with button.excel.open('rb') as stream:
            content = stream.read()
    else:
        raise ValidationError('Este botón no tiene una ficha de Excel.')
    names = sheet_names(content)
    name = name or names[0]
    origin = read_sheet_origins(content).get(name) or (read_origin(content) if len(names) == 1 else None)
    if len(names) != 1:
        content = single_sheet(content, name)
    elif name != names[0]:
        raise ValidationError('La hoja de Excel asociada al botón ya no está disponible.')
    return WorkbookDocument(content=content, is_motor=True, origin_uuid=origin)


@require_POST
@api_permissions()
def register_piece(request):
    if not capabilities(request.user)['can_change_excel']:
        return error_response('No tiene permiso para guardar piezas.', 403)
    legacy = request.path.startswith('/api/motor-library/')
    from .views import validate_excel
    from .plan_workbook import selected_motor_document, known_sheet, sheet_identity
    from .xlsx_package import sheet_names
    shared = None
    selected_name = None
    try:
        upload = request.FILES.get('file')
        if upload is not None:
            validate_excel(upload)
            content = upload.read()
            document = WorkbookDocument(name=upload.name, content=content, is_motor=True, origin_uuid=read_origin(content))
            data = request.POST
            revision = None
        else:
            data = json_body(request)
            if not legacy and 'plan_button_id' in data:
                document = plan_button_document(request.user, data.get('plan_kind'),
                    positive_integer(data.get('plan_id'), 'Plano'), positive_integer(data['plan_button_id'], 'Botón'))
                if document is None:
                    return error_response('Necesitas edición total en el plano para guardar sus fichas como piezas.', 403)
                revision = None
            else:
                document = get_object_or_404(WorkbookDocument, pk=positive_integer(data.get('workbook_id'), 'Ficha de la pieza'))
                if not can_edit_workbook(request.user, document):
                    return error_response('Solo el creador del plano o un administrador puede registrar cambios en sus fichas.', 403)
                revision = positive_integer(data.get('revision'), 'Versión de la ficha')
                if revision != document.revision:
                    raise RegistrationConflict('La ficha cambió. Recárguela antes de registrar la pieza.')
                if document.plan_mode in ('template', 'imported'):
                    shared, selected_name = document, data.get('sheet')
                    document = selected_motor_document(shared, selected_name)
        from .piece_service import piece_category, queue_catalog_sync
        from .motor_service import single_sheet
        from .models import ButtonCategory
        category = (ButtonCategory.objects.filter(name__iexact='Motores').first() if legacy and not data.get('category_id') else piece_category(data.get('category_id')))
        names = sheet_names(document.content)
        selected = data.get('sheet') or (names[0] if len(names) == 1 else None)
        if selected not in names:
            raise ValidationError('Seleccione la hoja que desea guardar como pieza.')
        if len(names) > 1 or document.plan_mode == 'source':
            if document.pk:
                shared, selected_name = document, selected
            from .xlsx_package import read_sheet_origins
            document = WorkbookDocument(name=document.name, content=single_sheet(document.content, selected), is_motor=True,
                origin_uuid=read_sheet_origins(document.content).get(selected))
        fingerprint, filled = inspect_motor(document.content)
        first_sheet = sheet_names(document.content)[0]
        existing = (known_motor(document, fingerprint=fingerprint) or known_sheet(document.content, first_sheet)) if legacy else (SavedPiece.objects.filter(uuid=document.origin_uuid).first() if document.origin_uuid else None)
        if existing:
            return JsonResponse({'error': f'Esta ficha ya pertenece a la pieza guardada «{existing.name}».', 'existing': saved_piece_data(existing)}, status=409)
        name, key = motor_name(data.get('name'))
        if legacy and not filled:
            raise ValidationError('Rellene los datos de la ficha antes de guardar la pieza.')
        key = key if legacy else f'{category.pk}:{key}'
        if SavedPiece.objects.filter(name_key=key).exists():
            return error_response('Ya existe una pieza con ese nombre en esta categoría. Elija otro nombre.', status=409)
        identifier = document.origin_uuid or uuid4()
        if PieceDeletion.objects.filter(pk=identifier).exists():
            identifier = uuid4()
        content = stamp_origin(document.content, identifier)
        filename = _safe_piece_filename(name)
        with transaction.atomic():
            snapshot = WorkbookDocument.objects.create(name=filename, content=content, is_motor=True, origin_uuid=identifier, updated_by=request.user)
            import hashlib
            piece_fingerprint = fingerprint if legacy else hashlib.sha256((key+fingerprint).encode()).hexdigest()
            record = SavedPiece.objects.create(uuid=identifier, name=name, name_key=key, fingerprint=piece_fingerprint,
                data_fingerprint=sheet_identity(document.content, first_sheet)[0] if legacy else '', workbook=snapshot, category=category, created_by=request.user)
            queue_catalog_sync()
            if shared:
                from .xlsx_package import read_sheet_origins, write_sheet_origins
                origins = read_sheet_origins(shared.content)
                origins[selected_name] = identifier
                combined = write_sheet_origins(shared.content, origins)
                changed = WorkbookDocument.objects.filter(pk=shared.pk, revision=revision).update(content=combined, revision=revision+1, updated_by=request.user, updated_at=timezone.now())
                if not changed:
                    raise RegistrationConflict('El libro cambió. Recárguelo antes de registrar la pieza.')
                shared.plan_sheets.filter(name=selected_name).update(origin_uuid=identifier)
                from . import live_plans
                for plan in workbook_plans(shared):
                    if not plan.draft_of_id:
                        live_plans.changed(plan, request.user)
            elif document.pk:
                changed = WorkbookDocument.objects.filter(pk=document.pk, revision=revision).update(content=content, origin_uuid=identifier, revision=revision+1, updated_by=request.user, updated_at=timezone.now())
                if not changed:
                    raise RegistrationConflict('La ficha cambió. Recárguela antes de registrar la pieza.')
        if shared:
            shared.refresh_from_db()
            sheet_for_view = None if data.get('context') == 'plan' else (selected_name if shared.plan_mode in ('template','imported') else None)
            result = workbook_data(shared, user=request.user, sheet_name=sheet_for_view, context=data.get('context') or 'motor')
        elif document.pk:
            document.refresh_from_db()
            result = workbook_data(document, user=request.user)
        else:
            result = None
        return JsonResponse({'motor' if legacy else 'piece': saved_piece_data(record), 'workbook': result}, status=201)
    except RegistrationConflict as exc:
        return error_response(exc, status=409)
    except IntegrityError:
        return error_response('Esa pieza o esa ficha ya se guardó. Actualice la sección Piezas guardadas.', status=409)
    except ValidationError as exc:
        return error_response(exc)
    except (OSError, CloudUnavailable):
        return error_response('La ficha de Excel del botón no está disponible.', 404)


@require_POST
@api_permissions()
def import_piece_document(request):
    if not capabilities(request.user)['can_change_excel']:
        return error_response('No tiene permiso para importar piezas.', 403)
    from .button_import import csv_workbook
    from .pdf_views import uploaded_document
    from .motor_service import template_bytes
    from .piece_service import piece_category
    upload = request.FILES.get('file')
    try:
        data = request.POST if upload is not None else json_body(request)
        if request.path.startswith('/api/motor-library/') and not data.get('category_id'):
            from .models import ButtonCategory
            category = ButtonCategory.objects.filter(name__iexact='Motores').first()
        else:
            category = piece_category(data.get('category_id'))
        with transaction.atomic():
            if upload is not None and Path(upload.name).suffix.lower() == '.csv':
                document = WorkbookDocument.objects.create(
                    name=Path(upload.name).with_suffix('.xlsx').name,
                    content=csv_workbook(upload), is_motor=True, updated_by=request.user,
                )
            elif upload is not None:
                document = uploaded_document(upload, request.user)
                document.is_motor = True
                document.save(update_fields=['is_motor'])
            elif data.get('blank') is True:
                document = WorkbookDocument.objects.create(name='Nueva pieza.xlsx', content=template_bytes(), is_motor=True, updated_by=request.user)
            else:
                raise ValidationError('Seleccione un Excel o CSV, o un formato predeterminado.')
            result = workbook_data(document, user=request.user)
            result['piece_category_id'] = str(category.pk) if category else None
    except ValidationError as exc:
        return error_response(exc)
    except (OSError, CloudUnavailable):
        return error_response('No se pudo almacenar el Excel en este momento. Intente nuevamente.', status=503)
    return JsonResponse({'workbook': result}, status=201)


@require_POST
@api_permissions()
def edit_piece(request, piece_id):
    if not capabilities(request.user)['can_change_excel']:
        return error_response('No tiene permiso para modificar piezas.', 403)
    from .terminal_monitor import is_monitor_enabled
    if is_monitor_enabled():
        from .piece_service import refresh_catalog
        try:
            refresh_catalog(force=True)
        except Exception:
            return error_response('No se pudo actualizar el catálogo. Reintente antes de editar la pieza.', 503)
    record = get_object_or_404(SavedPiece.objects.select_related('workbook'), pk=piece_id)
    try:
        with transaction.atomic():
            draft = WorkbookDocument.objects.create(name=record.workbook.name, content=record.workbook.content, is_motor=True, updated_by=request.user)
            result = workbook_data(draft, user=request.user)
    except ValidationError as exc:
        return error_response(exc)
    except (OSError, CloudUnavailable):
        return error_response('La ficha de la pieza no está disponible.', status=503)
    result.update(context='piece-edit', piece_category_id=str(record.category_id) if record.category_id else None,
        piece_name=record.name, piece_edit={'id':record.pk, 'revision':record.workbook.revision, 'update_url':reverse('update_piece',args=[record.pk])})
    return JsonResponse({'workbook':result})


@require_POST
@api_permissions()
def update_piece(request, piece_id):
    if not capabilities(request.user)['can_change_excel']:
        return error_response('No tiene permiso para modificar piezas.', 403)
    from .piece_service import piece_category, queue_catalog_sync
    from .motor_service import single_sheet
    from .xlsx_package import sheet_names
    import hashlib
    try:
        data = json_body(request)
        with transaction.atomic():
            record = get_object_or_404(SavedPiece.objects.select_for_update(of=('self',)).select_related('workbook'), pk=piece_id)
            expected = positive_integer(data.get('piece_revision'), 'Versión de la pieza')
            if expected != record.workbook.revision:
                raise RegistrationConflict('La pieza cambió. Cierre esta ficha y vuelva a pulsar Modificar para cargar la versión actual.')
            draft = get_object_or_404(WorkbookDocument, pk=positive_integer(data.get('workbook_id'), 'Excel'))
            if not can_edit_workbook(request.user, draft):
                return error_response('No tiene permiso para usar este Excel.', 403)
            if positive_integer(data.get('revision'), 'Versión del Excel') != draft.revision:
                raise RegistrationConflict('El Excel cambió. Recárguelo antes de guardar la pieza.')
            selected = data.get('sheet')
            if selected not in sheet_names(draft.content):
                raise ValidationError('Seleccione la hoja que desea guardar como pieza.')
            content = stamp_origin(single_sheet(draft.content, selected), record.uuid)
            name, key = motor_name(data.get('name',record.name))
            category = piece_category(data.get('category_id') or record.category_id)
            key = f'{category.pk}:{key}'
            if SavedPiece.objects.exclude(pk=record.pk).filter(name_key=key).exists():
                raise RegistrationConflict('Ya existe otra pieza con ese nombre en esta categoría.')
            fingerprint, _ = inspect_motor(content)
            previous_ref = record.workbook.__dict__.get('content')
            changed = WorkbookDocument.objects.filter(pk=record.workbook_id, revision=expected).update(content=content,
                revision=expected+1, name=_safe_piece_filename(name), updated_by=request.user, updated_at=timezone.now())
            if not changed:
                raise RegistrationConflict('La pieza cambió. Vuelva a abrirla antes de guardar.')
            if isinstance(previous_ref, str):
                _cleanup_doc_ref(previous_ref)
            record.name, record.name_key, record.category = name, key, category
            record.fingerprint = hashlib.sha256((str(record.uuid)+fingerprint).encode()).hexdigest()
            record.data_fingerprint, record.cloud_status = '', 'local'
            record.save(update_fields=['name','name_key','category','fingerprint','data_fingerprint','cloud_status'])
            if (draft.pk != record.workbook_id and draft.is_motor and not draft.plan_mode
                    and not SavedPiece.objects.filter(workbook_id=draft.pk).exists()
                    and not workbook_plans(draft)):
                draft_ref = draft.__dict__.get('content')
                draft.delete()
                if isinstance(draft_ref, str):
                    _cleanup_doc_ref(draft_ref)
            queue_catalog_sync()
        record.workbook.refresh_from_db()
        return JsonResponse({'piece':saved_piece_data(record)})
    except RegistrationConflict as exc:
        return error_response(exc,409)
    except IntegrityError:
        return error_response('Otra pieza ya utiliza ese nombre. Actualice el catálogo.',409)
    except ValidationError as exc:
        return error_response(exc)
    except (OSError, CloudUnavailable):
        return error_response('No se pudo actualizar la ficha de la pieza en este momento.', status=503)


@require_POST
@api_permissions()
def delete_piece(request, piece_id):
    if not capabilities(request.user)['can_change_excel']:
        return error_response('No tiene permiso para eliminar piezas.',403)
    from .piece_service import discard_piece, queue_catalog_sync
    try:
        data = json_body(request)
        with transaction.atomic():
            record = get_object_or_404(SavedPiece.objects.select_for_update(of=('self',)).select_related('workbook'), pk=piece_id)
            if positive_integer(data.get('revision'), 'Versión de la pieza') != record.workbook.revision:
                raise RegistrationConflict('La pieza cambió. Actualice el catálogo antes de eliminarla.')
            PieceDeletion.objects.get_or_create(pk=record.uuid)
            discard_piece(record)
            queue_catalog_sync()
        return JsonResponse({'deleted': True, 'cloud_status': 'local' if getattr(settings, 'PLANOS_ANDROID', False) else 'pending'})
    except RegistrationConflict as exc:
        return error_response(exc,409)
    except ValidationError as exc:
        return error_response(exc)
