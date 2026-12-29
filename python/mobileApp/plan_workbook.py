"""One XLSX per drawing; markers reference sheets rather than copied files."""
from collections import OrderedDict
from io import BytesIO
import hashlib
import json
from threading import Lock
import unicodedata
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Count
from django.utils import timezone
from django.shortcuts import get_object_or_404
from openpyxl import Workbook

from .models import ButtonCategory, Motor, PdfMarker, Plan, PlanWorkbookSheet, SavedMotor, WorkbookDocument
from .motor_service import inspect_motor, single_sheet, template_bytes, read_origin
from .xlsx_package import (append_sheet, arrange_sheets, remove_sheet, rename_sheet, sheet_names,
                           read_sheet_origins, unique_name, write_sheet_origins)

MAX_WORKBOOK_BYTES = 100 * 1024 * 1024
EMPTY_SHEET = 'Sin fichas'


class WorkbookConflict(ValidationError):
    pass


def markers(plan):
    return plan.markers if plan._meta.model_name == 'pdfplan' else plan.motors


def empty_workbook():
    book = Workbook()
    book.active.title = EMPTY_SHEET
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def discard_empty_sheet(document, content):
    if sheet_names(document.content) != [EMPTY_SHEET]:
        return content
    row = document.plan_sheets.filter(name=EMPTY_SHEET, is_listing=False).first()
    plan = plan_for_workbook(document)
    if not row or (plan and markers(plan).filter(sheet_name=EMPTY_SHEET).exists()):
        return content
    from .workbook_service import load_document
    workbook = load_document(document.content, read_only=True)
    try:
        if any(value is not None for values in workbook.active.values for value in values):
            return content
    finally:
        workbook.close()
    row.delete()
    return remove_sheet(content, EMPTY_SHEET)


def store(document, content, user):
    if len(content) > MAX_WORKBOOK_BYTES:
        raise ValidationError('El libro del plano supera el límite de 100 MB.')
    changed = WorkbookDocument.objects.filter(pk=document.pk, revision=document.revision).update(
        content=content, revision=document.revision + 1, updated_by=user, updated_at=timezone.now())
    if not changed:
        raise WorkbookConflict('Otro usuario modificó el libro. Actualice el plano e intente nuevamente.')
    document.refresh_from_db()
    try:
        from .terminal_monitor import on_workbook_saved
        on_workbook_saved(WorkbookDocument, document, created=False)
    except Exception:
        pass


def sheet_identity(content, name):
    """Compare actual motor values, independently of a sheet's display name."""
    from .workbook_service import load_document
    selected = single_sheet(content, name)
    _, filled = inspect_motor(selected)
    workbook = load_document(selected, read_only=False, data_only=False)
    try:
        cells = [[row, col, cell.value] for (row, col), cell in sorted(workbook.active._cells.items()) if cell.value is not None]
        key = hashlib.sha256(json.dumps(cells, ensure_ascii=False, default=str, separators=(',', ':')).encode()).hexdigest()
        return key, filled
    finally:
        workbook.close()


def _append(document, content, source_name, user, *, title=None, origin=None, deduplicate=True):
    rows = list(document.plan_sheets.filter(is_listing=False))
    if origin:
        existing = next((row for row in rows if row.origin_uuid == origin), None)
        if existing:
            return existing
    fingerprint, filled = sheet_identity(content, source_name)
    if deduplicate and filled:
        for row in rows:
            identity, has_data = sheet_identity(document.content, row.name)
            if has_data and identity == fingerprint:
                if origin and not row.origin_uuid:
                    origins = read_sheet_origins(document.content)
                    origins[row.name] = origin
                    store(document, write_sheet_origins(document.content, origins), user)
                    row.origin_uuid = origin
                    row.save(update_fields=['origin_uuid'])
                return row
    result, name = append_sheet(document.content, content, source_name, title or source_name)
    result = discard_empty_sheet(document, result)
    if origin:
        origins = read_sheet_origins(result)
        origins[name] = origin
        result = write_sheet_origins(result, origins)
    store(document, result, user)
    return PlanWorkbookSheet.objects.create(workbook=document, name=name, origin_uuid=origin, created_by=user)


def preserve_variant(document, content, name, user, origin, title):
    """A former independent copy can contain edits absent in the shared one."""
    if not origin:
        return
    current = document.plan_sheets.filter(origin_uuid=origin, is_listing=False).first()
    if current and sheet_identity(document.content, current.name)[0] != sheet_identity(content, name)[0]:
        _append(document, content, name, user, title=f'{title} (anterior)', deduplicate=True)


@transaction.atomic
def ensure_workbook(plan, user=None):
    """Upgrade an older drawing lazily, retaining all original documents."""
    queryset = type(plan).objects.select_for_update()
    if isinstance(plan, Plan):
        queryset = queryset.defer('svg')
    locked = queryset.get(pk=plan.pk)
    if locked.workbook_id:
        plan.workbook_id = locked.workbook_id
        return WorkbookDocument.objects.get(pk=locked.workbook_id)
    owner = user or plan.imported_by
    legacy_listing = locked.listing
    content = bytes(legacy_listing.content) if legacy_listing else empty_workbook()
    document = WorkbookDocument.objects.create(name='Excel del plano.xlsx', content=content, plan_mode='template', updated_by=owner)
    for index, name in enumerate(sheet_names(content)):
        is_listing = bool(legacy_listing and index == 0)
        PlanWorkbookSheet.objects.create(workbook=document, name=name, is_listing=is_listing,
            is_primary=is_listing, is_protected=is_listing, listing_order=int(is_listing), created_by=owner)
    copied = {}
    known_listings = {sheet_identity(document.content, row.name)[0]: row.name for row in document.plan_sheets.filter(is_listing=True)}
    for index, marker in enumerate(markers(locked).select_related('workbook')):
        original = marker.workbook
        if original:
            source = bytes(original.content)
            key = ('document', original.pk)
        elif isinstance(marker, Motor) and marker.excel:
            with marker.excel.open('rb') as stream:
                source = stream.read()
            key = ('legacy', marker.pk)
        else:
            source, key = template_bytes(), ('blank', marker.pk)
        if key not in copied:
            names = sheet_names(source)
            copied[key] = []
            for number, name in enumerate(names):
                if len(names) > 1:
                    existing_listing = known_listings.get(sheet_identity(source, name)[0])
                    if existing_listing:
                        copied[key].append(existing_listing)
                        continue
                origin = (original.origin_uuid if original else read_origin(source)) if len(names) == 1 else None
                title = f'Motor {index+1}' if len(names) == 1 else name
                preserve_variant(document, source, name, owner, origin, title)
                record = _append(document, source, name, owner,
                    title=title, origin=origin,
                    deduplicate=True)
                copied[key].append(record.name)
        marker.workbook = document
        names = sheet_names(source)
        listing_names = set(document.plan_sheets.filter(is_listing=True).values_list('name', flat=True))
        first = next((position for position, name in enumerate(names)
            if copied[key][position] not in listing_names and not name.casefold().startswith('listado')), None)
        if first is None:
            first = next((position for position, name in enumerate(copied[key]) if name not in listing_names), None)
        marker.sheet_name = copied[key][first] if first is not None else ''
        fields = ['workbook', 'sheet_name']
        if isinstance(marker, Motor):
            marker.excel_sheets = [marker.sheet_name] if marker.sheet_name else []
            fields.append('excel_sheets')
        marker.save(update_fields=fields)
    locked.workbook = locked.listing = document
    locked.save(update_fields=['workbook', 'listing'])
    plan.workbook = plan.listing = document
    return document


def plan_for_workbook(document):
    return document.cad_workspaces.first() or document.pdf_workspaces.first()


def can_delete_listing(record, user, plan=None):
    from .authorization import can_edit_plan_fully

    plan = plan or plan_for_workbook(record.workbook)
    return bool(user and plan and can_edit_plan_fully(user, plan))


WORKBOOK_UNAVAILABLE = 'El Excel de este plano no está disponible. El dibujo y sus sectores se conservan.'
_SHEET_ORDER_CACHE = OrderedDict()
_SHEET_ORDER_LOCK = Lock()


def _cached_sheet_names(document):
    file_ref = document.__dict__.get('content')
    if not isinstance(file_ref, str) or not file_ref:
        return sheet_names(document.content)
    storage_id = id(getattr(default_storage, '_wrapped', default_storage))
    cache_key = (str(getattr(settings, 'MEDIA_ROOT', '')), storage_id, file_ref)
    if not default_storage.exists(file_ref):
        with _SHEET_ORDER_LOCK:
            _SHEET_ORDER_CACHE.pop(cache_key, None)
        raise FileNotFoundError(file_ref)
    with _SHEET_ORDER_LOCK:
        cached = _SHEET_ORDER_CACHE.get(cache_key)
        if cached is not None:
            _SHEET_ORDER_CACHE.move_to_end(cache_key)
            return cached
    names = tuple(sheet_names(document.content))
    with _SHEET_ORDER_LOCK:
        _SHEET_ORDER_CACHE[cache_key] = names
        if len(_SHEET_ORDER_CACHE) > 128:
            _SHEET_ORDER_CACHE.popitem(last=False)
    return names


def workspace_data(plan, user=None, *, document=None, summary=False, allow_unavailable=False):
    from .pdf_views import workbook_data

    counts = {item['sheet_name']: item['count']
              for item in markers(plan).values('sheet_name').annotate(count=Count('pk'))}
    categories = list(ButtonCategory.objects.values('id', 'name', 'maintenance_required'))
    try:
        if document is None and not summary:
            document = ensure_workbook(plan, user)
        rows = list(document.plan_sheets.all()) if document else []
        if document and not summary:
            by_name = {row.name: row for row in rows}
            rows = [by_name[name] for name in _cached_sheet_names(document) if name in by_name]
    except (OSError, ValidationError):
        if not allow_unavailable:
            raise
        return {'workbook': None, 'workbook_mode': '', 'sheet_options': [], 'listings': [], 'listing': None,
                'button_categories': categories, 'binding_counts': counts, 'workbook_error': WORKBOOK_UNAVAILABLE}
    listing_rows = sorted((row for row in rows if row.is_listing), key=lambda row: (not row.is_primary, row.listing_order, row.pk))
    listings = [{
        'id': row.pk, 'name': row.name, 'sheet': row.name,
        'is_primary': row.is_primary, 'is_protected': row.is_protected, 'can_delete': can_delete_listing(row, user, plan),
    } for row in listing_rows]
    listing = workbook_data(document, sheets=False, sheet_name=listings[0]['name'], context='listing') if listings else None
    return {'workbook': workbook_data(document, sheets=False) if document else None,
            'workbook_mode': document.plan_mode if document else '',
        'sheet_options': [{'name': row.name, 'is_listing': row.is_listing} for row in rows
                          if not (row.name == EMPTY_SHEET and not row.is_listing and document.plan_mode == 'template')],
        'button_categories': categories,
        'listings': listings, 'listing': listing,
        'binding_counts': counts}


def bind(marker, document, name):
    marker.workbook = document
    marker.sheet_name = name
    fields = ['workbook', 'sheet_name']
    if isinstance(marker, Motor):
        marker.excel_sheets = [name] if name else []
        fields.append('excel_sheets')
    marker.save(update_fields=fields)


def marker_assignment(request, marker):
    from .button_import import inspect_button_file
    from .pdf_views import json_body

    upload = request.FILES.get('file')
    if upload is not None:
        data = request.POST
        if data.get('action') == 'inspect':
            return inspect_button_file(upload, data.get('source_sheet'), preview=True)
    else:
        data = json_body(request)
    assign_marker(marker, request.user, data, upload)


def button_category(value):
    try:
        return ButtonCategory.objects.get(pk=UUID(str(value)))
    except (ValueError, ButtonCategory.DoesNotExist) as exc:
        raise ValidationError('Seleccione una categoría disponible.') from exc


def new_button_options(request, plan):
    from .pdf_views import json_body

    upload = request.FILES.get('file')
    if upload is None:
        data = json_body(request)
    else:
        try:
            data = json.loads(request.POST.get('placement', ''))
        except ValueError as exc:
            raise ValidationError('La ubicación del botón no es válida.') from exc
        if not isinstance(data, dict):
            raise ValidationError('La ubicación del botón no es válida.')
    origin = data.get('origin')
    if origin == 'copy' and upload is None:
        from .workbook_service import positive_integer
        source = get_object_or_404(markers(plan), pk=positive_integer(data.get('copy_button_id'), 'Botón'))
        data['button_color'] = source.button_color
        return data, source.category, ('copy', source.pk), None
    from .button_descriptions import clean_color, clean_rows
    data['button_color'] = clean_color(data.get('button_color', ''))
    if 'descriptions' in data:
        data['descriptions'] = clean_rows(data['descriptions'])
    if 'show_description' in data and type(data['show_description']) is not bool:
        raise ValidationError('Indica si el botón mostrará su descripción.')
    if origin is None and upload is None and 'category_id' not in data:
        return data, None, None, None
    staged_id = data.get('staged_file_id') or data.get('staged_id')
    if origin == 'upload' and upload is None and staged_id:
        from .button_import import peek_staged_upload
        staged = peek_staged_upload(request.user, staged_id)
        category = button_category(data.get('category_id'))
        return data, category, ('staged', staged_id, *staged), None
    if origin not in ('blank', 'upload', 'piece', 'sheet') or (origin == 'upload') != (upload is not None):
        raise ValidationError('Elija un origen disponible para la ficha.')
    category = button_category(data.get('category_id'))
    if origin == 'piece':
        from .workbook_service import positive_integer
        record = get_object_or_404(SavedMotor.objects.select_related('category'),
                                   pk=positive_integer(data.get('saved_piece_id'), 'Pieza'))
        if record.category_id:
            category = record.category
        origin = ('piece', record.pk)
    if origin == 'sheet':
        if not isinstance(data.get('sheet'), str) or not data['sheet']:
            raise ValidationError('Elija una hoja del plano.')
        origin = ('sheet', data['sheet'])
    return data, category, origin, upload


def initialize_button(marker, user, origin, upload):
    if isinstance(origin, tuple) and origin[0] == 'copy':
        copy_button(marker, user, origin[1])
    elif isinstance(origin, tuple) and origin[0] == 'sheet':
        assign_marker(marker, user, {'sheet': origin[1]})
    elif isinstance(origin, tuple) and origin[0] == 'piece':
        stage_piece_source(marker, user, origin[1])
    elif isinstance(origin, tuple) and origin[0] == 'staged':
        stage_button_source(
            marker, user, None, selected=origin[4],
            pre_inspected=(origin[2], origin[3], origin[4], origin[5]), staged_id=origin[1],
        )
    elif origin == 'upload':
        stage_button_source(marker, user, upload)
    elif origin == 'blank':
        assign_marker(marker, user, {'blank': True})
    else:
        initialize_marker(marker, user)


def resolve_button_workbook(button, *, plan_workbook=None, plan_sheet_names=None):
    """Resolve (document, sheet_name, is_source) even if button.workbook_id drifted to NULL."""
    if button.source_workbook_id:
        return button.source_workbook, button.source_sheet, True
    sheet = button.sheet_name or ''
    document = button.workbook if button.workbook_id else None
    fallback = plan_workbook
    if fallback is None and button.plan_id and button.plan.workbook_id:
        fallback = button.plan.workbook

    def sheet_in_fallback(name):
        if not fallback or not name:
            return False
        if plan_sheet_names is not None:
            return name in plan_sheet_names
        return fallback.plan_sheets.filter(name=name, is_listing=False).exists()

    if sheet:
        if document is None and fallback is not None:
            document = fallback
        elif (document is not None and fallback is not None and document.pk != fallback.pk
              and sheet_in_fallback(sheet)
              and not document.plan_sheets.filter(name=sheet, is_listing=False).exists()):
            document = fallback
    elif button.source_sheet and fallback is not None and sheet_in_fallback(button.source_sheet):
        document = fallback
        sheet = button.source_sheet
    if document is not None and (sheet or not document.plan_mode):
        return document, sheet, False
    return None, '', False


def copy_button(marker, user, source_id):
    from .maintenance import require_schedule

    source = get_object_or_404(markers(marker.plan).select_for_update(), pk=source_id)
    require_schedule(source.category, marker.next_maintenance)
    fields = ['category', 'descriptions', 'button_color', 'show_description', 'button_scale',
              'piece_source', 'has_area', 'area_shape', 'area_radius_x', 'area_radius_y', 'area_color']
    for field in fields:
        setattr(marker, field, getattr(source, field))
    if isinstance(marker, PdfMarker):
        marker.label = source.label
        fields.append('label')
    elif source.name != f'Botón {markers(marker.plan).filter(pk__lte=source.pk).count()}':
        marker.name = source.name
        fields.append('name')

    book, sheet, content, pieces = source.source_workbook, source.source_sheet, None, {}
    if book:
        content, pieces = book.content, book.source_pieces
    else:
        resolved_book, resolved_sheet, _ = resolve_button_workbook(source)
        if resolved_book is not None:
            book = resolved_book
            sheet = resolved_sheet or sheet_names(book.content)[0]
            content = single_sheet(book.content, sheet)
        elif isinstance(source, Motor) and source.excel:
            with source.excel.open('rb') as stream:
                content = stream.read()
            sheet = sheet_names(content)[0]

    if content is not None:
        marker.source_workbook = WorkbookDocument.objects.create(
            name=book.name if book else source.excel_name or 'Ficha.xlsx', content=content,
            plan_mode='source', source_pieces=pieces, updated_by=user,
        )
        marker.source_sheet = sheet
        fields.extend(['source_workbook', 'source_sheet'])
    marker.save(update_fields=fields)


def stage_button_source(marker, user, upload, selected=None, *, pre_inspected=None, staged_id=None):
    from pathlib import Path
    from django.db import transaction
    from .button_import import delete_staged_upload, inspect_button_file

    if pre_inspected is not None:
        orig_name, content, chosen, sheets = pre_inspected
        if selected and selected != chosen:
            if selected not in sheets:
                raise ValidationError('La hoja elegida no está disponible en ese archivo.')
            chosen = selected
        sheet = chosen
        if staged_id:
            transaction.on_commit(lambda sid=staged_id: delete_staged_upload(sid))
    else:
        orig_name = upload.name
        content, sheet, sheets = inspect_button_file(upload, selected, allow_default=True, return_sheets=True)
    plan = marker.plan
    if plan.auto_save and not plan.draft_of_id and len(sheets) == 1 and not marker.piece_source:
        document = ensure_workbook(plan, user)
        record = _append(document, content, sheet, user, deduplicate=False)
        previous = marker.source_workbook_id
        if marker.piece_source or previous or marker.source_sheet or marker.source_output or marker.source_revision is not None:
            marker.piece_source = False
            marker.source_workbook = None
            marker.source_sheet = marker.source_output = ''
            marker.source_revision = None
            marker.save(update_fields=['piece_source', 'source_workbook', 'source_sheet', 'source_output', 'source_revision'])
        bind(marker, document, record.name)
        if previous:
            WorkbookDocument.objects.filter(pk=previous, plan_mode='source').delete()
        return
    name = orig_name if orig_name.lower().endswith('.xlsx') else Path(orig_name).stem + '.xlsx'
    previous = marker.source_workbook_id
    marker.source_workbook = WorkbookDocument.objects.create(
        name=name[:255], content=content, plan_mode='source', updated_by=user,
    )
    marker.source_sheet = sheet
    marker.source_revision = None
    marker.piece_source = False
    marker.save(update_fields=['source_workbook', 'source_sheet', 'source_revision', 'piece_source'])
    if previous:
        WorkbookDocument.objects.filter(pk=previous, plan_mode='source').delete()


def stage_piece_source(marker, user, piece_id):
    """Use the selected piece's workbook as the base of the button's independent copy."""
    from .maintenance import require_schedule
    from .models import PieceDeletion
    records = SavedMotor.objects.select_related('workbook', 'category').exclude(uuid__in=PieceDeletion.objects.values('id'))
    selected = get_object_or_404(records, pk=piece_id)
    if selected.category_id and selected.category_id != marker.category_id:
        require_schedule(selected.category, marker.next_maintenance)

    def catalog_title(record):
        return record.cloud_sheet or f'{record.category.name if record.category_id else "Piezas"}-{record.name}'

    def catalog_entry(record):
        return {'id': str(record.uuid), 'name': record.name,
                'category_id': str(record.category_id) if record.category_id else None,
                'category_name': record.category.name if record.category_id else ''}

    selected_content = bytes(selected.workbook.content)
    original_name, *other_sheets = sheet_names(selected_content)
    if other_sheets:
        selected_content = single_sheet(selected_content, original_name)
    content, chosen = rename_sheet(selected_content, original_name, catalog_title(selected))
    if len(content) > MAX_WORKBOOK_BYTES:
        raise ValidationError('El catálogo supera el máximo de 100 MB para la copia del botón.')
    mapping, origins = {chosen: catalog_entry(selected)}, {chosen: selected.uuid}
    for record in records.exclude(pk=selected.pk).order_by('name_key', 'id').iterator(chunk_size=20):
        try:
            source = bytes(record.workbook.content)
            content, title = append_sheet(content, source, sheet_names(source)[0], catalog_title(record))
        except (OSError, ValidationError):
            continue
        mapping[title] = catalog_entry(record)
        origins[title] = record.uuid
        if len(content) > MAX_WORKBOOK_BYTES:
            raise ValidationError('El catálogo supera el máximo de 100 MB para la copia del botón.')
    previous = marker.source_workbook_id
    marker.source_workbook = WorkbookDocument.objects.create(name='Piezas del botón.xlsx', content=write_sheet_origins(content,origins),
        plan_mode='source', source_pieces=mapping, updated_by=user)
    marker.source_sheet, marker.source_revision, marker.piece_source = chosen, None, True
    if selected.category_id:
        marker.category = selected.category
    marker.save(update_fields=['source_workbook','source_sheet','source_revision','piece_source','category'])
    if previous:
        WorkbookDocument.objects.filter(pk=previous,plan_mode='source').delete()


def source_workbook_data(marker, assign_url):
    from .pdf_views import workbook_data

    return {
        **workbook_data(marker.source_workbook, sheets=False, context='button-source', preferred_sheet=marker.source_sheet),
        'preferred_sheet': marker.source_sheet,
        'select_source_url': assign_url,
    }


def materialize_button_sources(plan, user):
    """Update only the selected sheet of each source in the shared workbook."""
    document = ensure_workbook(plan, user)
    dirty = list(markers(plan).select_for_update().filter(source_workbook__isnull=False).order_by('pk'))
    if not dirty:
        return False
    working_content = None
    active_names = None
    obsolete_names = set()
    created_names = []
    updated_markers = []
    empty_checked = False
    for marker in dirty:
        source = marker.source_workbook
        if marker.source_revision == source.revision and marker.sheet_name == marker.source_output:
            continue
        if working_content is None:
            working_content = bytes(document.content)
            active_names = set(document.plan_sheets.values_list('name', flat=True))
        name = marker.source_sheet
        old = marker.source_output
        previous = False
        if old and old == marker.sheet_name and not markers(plan).exclude(pk=marker.pk).filter(sheet_name=old).exists():
            previous = document.plan_sheets.filter(name=old, is_listing=False).exists()
        remove_first = previous and len(active_names) > 1 and old in active_names
        if remove_first:
            working_content = remove_sheet(working_content, old)
            active_names.discard(old)
            obsolete_names.add(old)
        working_content, title = append_sheet(
            working_content, source.content, name,
            name if marker.piece_source else old if remove_first else name,
        )
        active_names.add(title)
        if not empty_checked and EMPTY_SHEET in active_names:
            empty_checked = True
            next_content = discard_empty_sheet(document, working_content)
            if EMPTY_SHEET not in sheet_names(next_content):
                working_content = next_content
                active_names.discard(EMPTY_SHEET)
                obsolete_names.add(EMPTY_SHEET)
        if previous and not remove_first and old in active_names:
            working_content = remove_sheet(working_content, old)
            active_names.discard(old)
            obsolete_names.add(old)
            if not marker.piece_source and title != old and old not in active_names:
                working_content, title = rename_sheet(working_content, title, old)
                active_names.add(title)
        if title not in created_names:
            created_names.append(title)
        marker_origin = source.origin_uuid or read_sheet_origins(source.content).get(name)
        marker.workbook = document
        marker.sheet_name = title
        marker.source_output = title
        marker.source_revision = source.revision
        if isinstance(marker, Motor):
            marker.excel_sheets = [title] if title else []
        updated_markers.append((marker, marker_origin))
    if not updated_markers:
        return False
    store(document, working_content, user)
    if obsolete_names:
        document.plan_sheets.filter(name__in=obsolete_names).delete()
    existing_rows = set(document.plan_sheets.values_list('name', flat=True))
    origin_by_title = {title: origin for m, origin in updated_markers for title in (m.sheet_name,) if origin}
    PlanWorkbookSheet.objects.bulk_create([
        PlanWorkbookSheet(workbook=document, name=title, origin_uuid=origin_by_title.get(title), created_by=user)
        for title in created_names if title not in existing_rows
    ])
    fields = ['workbook', 'sheet_name', 'source_output', 'source_revision']
    updated_objs = [m for m, _ in updated_markers]
    if isinstance(updated_objs[0], Motor):
        fields.append('excel_sheets')
    markers(plan).bulk_update(updated_objs, fields)
    return True


@transaction.atomic
def organize_project_sheets(plan, user):
    """Use the category and marker order as the authoritative exported tab names."""
    document = ensure_workbook(plan, user)
    rows = {row.name: row for row in document.plan_sheets.all()}
    buttons = list(markers(plan).select_for_update(of=('self',)).select_related('category').order_by('pk'))
    content = bytes(document.content)
    names = sheet_names(content)
    retained = {button.sheet_name for button in buttons if button.sheet_name}
    retained.update(row.name for row in rows.values() if row.is_listing)
    retained.intersection_update(names)
    if retained:
        for name in names:
            if name not in retained:
                content = remove_sheet(content, name)
    else:
        # XLSX requires one worksheet even when the plan has no buttons/listings.
        if names != [EMPTY_SHEET]:
            content = empty_workbook()
        retained = {EMPTY_SHEET}
        if EMPTY_SHEET not in rows:
            rows[EMPTY_SHEET] = PlanWorkbookSheet.objects.create(
                workbook=document, name=EMPTY_SHEET, created_by=user)
    removed = set(rows) - retained
    if removed:
        document.plan_sheets.filter(name__in=removed).delete()
        rows = {name: row for name, row in rows.items() if name in retained}
    if content != bytes(document.content):
        origins = read_sheet_origins(content)
        if origins:
            content = write_sheet_origins(content, {name: origin for name, origin in origins.items() if name in retained})
    groups = {}
    for button in buttons:
        row = rows.get(button.sheet_name)
        if row and not row.is_listing and button.category_id:
            groups.setdefault(row.name, {}).setdefault(button.category.name, []).append(button)

    targets = {}
    categories = {}
    piece_sheets = {button.sheet_name for button in buttons if button.piece_source}
    for name, by_category in groups.items():
        for index, (category, assigned) in enumerate(by_category.items()):
            target = name
            if index:
                # Existing links within a category still share their sheet.
                # A sheet used by another category needs its own named tab.
                content, target = append_sheet(content, content, name, category)
                if len(content) > MAX_WORKBOOK_BYTES:
                    raise ValidationError('El libro del plano supera el límite de 100 MB.')
                rows[target] = PlanWorkbookSheet.objects.create(workbook=document, name=target, created_by=user)
            categories.setdefault(category, []).append((assigned[0].pk, target))
            targets.update((button.pk, target) for button in assigned)

    def alphabetic(value):
        return ''.join(char for char in unicodedata.normalize('NFKD', value.casefold()) if not unicodedata.combining(char))

    categorized = {name for entries in categories.values() for _, name in entries}
    occupied = {name.casefold() for name in rows if name not in categorized}
    occupied.update(name.casefold() for name in piece_sheets)
    ordered = [row.name for row in sorted(rows.values(), key=lambda row: (not row.is_primary, row.listing_order, row.pk)) if row.is_listing]
    renamed = {}
    for category in sorted(categories, key=lambda value: (alphabetic(value), value.casefold())):
        entries = sorted(categories[category])
        base = unique_name([], category)
        next_number = 1
        for _, name in entries:
            if name in piece_sheets:
                ordered.append(name)
                continue
            title = base
            if len(entries) > 1 or title.casefold() in occupied:
                while True:
                    suffix = f' {next_number}'
                    title = base[:31 - len(suffix)].rstrip() + suffix
                    next_number += 1
                    if title.casefold() not in occupied:
                        break
            occupied.add(title.casefold())
            ordered.append(name)
            if title != name:
                renamed[name] = title
    names = sheet_names(content)
    ordered.extend(name for name in names if name not in rows or (name not in categorized and not rows[name].is_listing))
    repaired = [button for button in buttons if button.sheet_name and button.workbook_id != document.pk]
    if not renamed and ordered == names and content == bytes(document.content) and not removed:
        if repaired:
            for button in repaired:
                button.workbook = document
            markers(plan).bulk_update(repaired, ['workbook'])
            return True
        return False
    result = arrange_sheets(content, renamed, ordered)
    store(document, result, user)
    changing = [rows[name] for name in renamed]
    for row in changing:
        PlanWorkbookSheet.objects.filter(pk=row.pk).update(name=uuid4().hex[:31])
        row.name = renamed[row.name]
    PlanWorkbookSheet.objects.bulk_update(changing, ['name'])
    fields = ['workbook', 'sheet_name', 'source_output']
    if plan._meta.model_name == 'plan':
        fields.append('excel_sheets')
    for button in buttons:
        original = button.sheet_name
        target = targets.get(button.pk, original)
        button.sheet_name = renamed.get(target, target)
        if button.sheet_name and button.workbook_id != document.pk:
            button.workbook = document
        if button.source_output == original:
            button.source_output = button.sheet_name
        if isinstance(button, Motor) and button.sheet_name:
            button.excel_sheets = [button.sheet_name]
    markers(plan).bulk_update(buttons, fields)
    return True


@transaction.atomic
def assign_marker(marker, user, data=None, upload=None):
    from .maintenance import require_schedule, update_schedule

    data = data or {}
    if data.get('action') == 'set_category' and upload is None:
        marker.refresh_from_db(from_queryset=type(marker).objects.select_for_update())
        value = data.get('category_id')
        category = button_category(value) if value else None
        if 'maintenance' in data:
            changes = update_schedule(marker, data['maintenance'], user, category=category)
        else:
            require_schedule(category, marker.next_maintenance)
            changes = {}
        for field, value in changes.items():
            setattr(marker, field, value)
        marker.category = category
        marker.save(update_fields=['category', *changes])
        if changes and not marker.plan.draft_of_id:
            from .maintenance_reports import refresh_button_inboxes
            refresh_button_inboxes(marker)
        return None
    if data.get('action') == 'stage' and upload is not None:
        marker.refresh_from_db(from_queryset=type(marker).objects.select_for_update())
        stage_button_source(marker, user, upload, data.get('source_sheet'))
        return None
    if data.get('action') == 'select_source' and upload is None:
        marker.refresh_from_db(from_queryset=type(marker).objects.select_for_update())
        name = data.get('source_sheet')
        if not marker.source_workbook_id or data.get('source_workbook_id') != marker.source_workbook_id:
            raise WorkbookConflict('El archivo asociado cambió. Vuelva a abrir la ficha.')
        if name not in sheet_names(marker.source_workbook.content):
            raise ValidationError('Elija una hoja del archivo asociado al botón.')
        if name != marker.source_sheet:
            marker.source_sheet = name
            marker.source_revision = None
            fields=['source_sheet', 'source_revision']
            info = marker.source_workbook.source_pieces.get(name,{}) if marker.piece_source else {}
            category = ButtonCategory.objects.filter(pk=info['category_id']).first() if info.get('category_id') else None
            if category and category.pk != marker.category_id:
                require_schedule(category, marker.next_maintenance)
                marker.category = category
                fields.append('category')
            marker.save(update_fields=fields)
        return None
    document = ensure_workbook(marker.plan, user)
    if upload:
        from .button_import import inspect_button_file

        selected = data.get('source_sheet')
        source, name = inspect_button_file(upload, selected)
        record = _append(document, source, name, user, origin=None if selected else read_origin(source),
                         deduplicate=not selected)
    elif data.get('sheet'):
        record = document.plan_sheets.filter(name=data['sheet'], is_listing=False).first()
        if not record:
            raise ValidationError('Seleccione una hoja de motor del Excel de este plano.')
    elif data.get('saved_piece_id'):
        from .workbook_service import positive_integer
        marker.refresh_from_db(from_queryset=type(marker).objects.select_for_update())
        stage_piece_source(marker,user,positive_integer(data['saved_piece_id'],'Pieza'))
        return None
    elif data.get('saved_motor_id'):
        from .workbook_service import positive_integer
        record_motor = get_object_or_404(SavedMotor, pk=positive_integer(data.get('saved_piece_id') or data.get('saved_motor_id'), 'Pieza guardada'))
        names = sheet_names(record_motor.workbook.content)
        source_name = next((name for name in names if not name.casefold().startswith('listado')), names[0])
        record = _append(document, record_motor.workbook.content, source_name, user,
            title=record_motor.name, origin=record_motor.uuid)
    elif data.get('workbook_id'):
        from .authorization import can_access_plan, is_administrator, workbook_plans
        from .workbook_service import positive_integer
        source = get_object_or_404(WorkbookDocument, pk=positive_integer(data['workbook_id'], 'Excel'))
        source_plans = workbook_plans(source)
        if source_plans:
            if not any(can_access_plan(user, p) for p in source_plans):
                raise PermissionError('No tiene acceso al Excel seleccionado.')
        elif (source.is_motor or source.plan_mode == 'source') and not (
            is_administrator(user) or source.updated_by_id == user.pk
            or SavedMotor.objects.filter(workbook=source).exists()
        ):
            raise PermissionError('No tiene acceso al Excel seleccionado.')
        names = sheet_names(source.content)
        candidate = source.plan_sheets.filter(is_listing=False).first() if source.plan_mode else None
        name = data.get('source_sheet') or (candidate.name if candidate else names[0])
        if source.pk == document.pk:
            record = document.plan_sheets.filter(name=name, is_listing=False).first()
            if not record:
                raise ValidationError('Elija una hoja de motor.')
        else:
            record = _append(document, source.content, name, user, origin=source.origin_uuid)
    elif data.get('source_motor_id'):
        from .workbook_service import positive_integer
        motor = get_object_or_404(Motor.objects.select_related('workbook'), pk=positive_integer(data['source_motor_id'], 'Motor'))
        if motor.workbook_id:
            source, names = motor.workbook.content, sheet_names(motor.workbook.content)
            name = motor.sheet_name or names[0]
            origin = motor.workbook.plan_sheets.filter(name=name).values_list('origin_uuid', flat=True).first() if motor.workbook.plan_mode else motor.workbook.origin_uuid
        elif motor.excel:
            with motor.excel.open('rb') as stream:
                source = stream.read()
            name, origin = sheet_names(source)[0], read_origin(source)
        else:
            raise ValidationError('El motor seleccionado no tiene una ficha.')
        record = _append(document, source, name, user, origin=origin)
    elif data.get('blank'):
        source = template_bytes()
        title = marker.category.name if marker.category_id else f'Motor {document.plan_sheets.exclude(name=EMPTY_SHEET).filter(is_listing=False).count()+1}'
        record = _append(document, source, sheet_names(source)[0], user,
            title=title, deduplicate=False)
    else:
        raise ValidationError('Elija una hoja, una ficha vacía o un motor guardado.')
    marker.piece_source = False
    marker.save(update_fields=['piece_source'])
    bind(marker, document, record.name)
    if marker.source_workbook_id:
        source_id = marker.source_workbook_id
        marker.source_workbook = None
        marker.source_sheet = marker.source_output = ''
        marker.source_revision = None
        marker.save(update_fields=['source_workbook', 'source_sheet', 'source_output', 'source_revision'])
        WorkbookDocument.objects.filter(pk=source_id, plan_mode='source').delete()
    return record


@transaction.atomic
def initialize_marker(marker, user):
    document = ensure_workbook(marker.plan, user)
    if document.plan_mode == 'template':
        # ensure_workbook may have already upgraded a newly created marker.
        marker.refresh_from_db()
        if not marker.sheet_name:
            assign_marker(marker, user, {'blank': True})
    else:
        bind(marker, document, '')


@transaction.atomic
def import_workbook(plan, filename, content, user, *, first_as_listing=False):
    document = ensure_workbook(plan, user)
    # Build first; conditional store prevents replacing a concurrent edit.
    previous = bytes(document.content)
    old_records = {row.name: row for row in document.plan_sheets.all()}
    old_mode = document.plan_mode
    old_markers = list(markers(plan).all())
    names = sheet_names(content)
    origins = read_sheet_origins(content)
    if not names:
        raise ValidationError('El Excel debe contener hojas.')
    preserved = {}
    for record in old_records.values():
        if not record.is_listing:
            _, filled = sheet_identity(previous, record.name)
            preserved[record.name] = filled
    store(document, content, user)
    document.name, document.plan_mode = filename[:255], 'imported'
    document.save(update_fields=['name', 'plan_mode'])
    document.plan_sheets.all().delete()
    for index, name in enumerate(names):
        is_listing = first_as_listing and index == 0
        PlanWorkbookSheet.objects.create(workbook=document, name=name, is_listing=is_listing,
            is_primary=is_listing, is_protected=is_listing, listing_order=int(is_listing),
            origin_uuid=None if is_listing else origins.get(name), created_by=user)
    remap = {}
    for old_name, filled in preserved.items():
        if filled:
            origin = old_records[old_name].origin_uuid if old_name in old_records else None
            preserve_variant(document, previous, old_name, user, origin, old_name)
            remap[old_name] = _append(document, previous, old_name, user, title=old_name, origin=origin).name
    # Preserve user-created and filled previous listings as additional sheets.
    from .project_views import listing_template
    baseline = listing_template(markers(plan).count())
    baseline_key, _ = sheet_identity(baseline, sheet_names(baseline)[0])
    new_primary_key = sheet_identity(content, names[0])[0] if first_as_listing else None
    number = 2 if first_as_listing else 1
    for row in old_records.values():
        if not row.is_listing:
            continue
        identity, _ = sheet_identity(previous, row.name)
        if first_as_listing and row.is_primary and row.is_protected and old_mode == 'template' and identity == baseline_key:
            continue
        if (row.is_primary or row.is_protected) and identity == new_primary_key:
            continue
        result, title = append_sheet(document.content, previous, row.name, f'Listado motores {number}' if first_as_listing else row.name)
        result = discard_empty_sheet(document, result)
        store(document, result, user)
        PlanWorkbookSheet.objects.create(workbook=document, name=title, is_listing=True,
            is_primary=number == 1, listing_order=number, is_protected=row.is_protected, created_by=row.created_by)
        number += 1
    stale_source_ids = [marker.source_workbook_id for marker in old_markers if marker.source_workbook_id]
    for marker in old_markers:
        if marker.source_workbook_id:
            marker.source_workbook = None
            marker.source_sheet = marker.source_output = ''
            marker.source_revision = None
            marker.save(update_fields=['source_workbook', 'source_sheet', 'source_output', 'source_revision'])
        bind(marker, document, remap.get(marker.sheet_name, ''))
    if stale_source_ids:
        WorkbookDocument.objects.filter(
            pk__in=stale_source_ids, plan_mode='source', markers__isnull=True, motors__isnull=True,
        ).delete()
    plan.workbook = plan.listing = document
    plan.save(update_fields=['workbook', 'listing'])
    return document


@transaction.atomic
def add_listing(plan, user, upload=None, selected=None):
    from .project_views import listing_template
    from .button_import import inspect_button_file
    document = ensure_workbook(plan, user)
    if upload:
        content, source = inspect_button_file(upload, selected, allow_default=True, flatten_formulas=False)
    else:
        content = listing_template(markers(plan).count())
        source = sheet_names(content)[0]
    number = max([0] + list(document.plan_sheets.filter(is_listing=True).values_list('listing_order', flat=True))) + 1
    content, name = append_sheet(document.content, content, source, 'Listado' if number == 1 else f'Listado motores {number}')
    content = discard_empty_sheet(document, content)
    store(document, content, user)
    return PlanWorkbookSheet.objects.create(workbook=document, name=name, is_listing=True,
        is_primary=number == 1, listing_order=number, created_by=user)


@transaction.atomic
def change_primary_listing(plan, name, user):
    document = ensure_workbook(plan, user)
    record = document.plan_sheets.filter(name=name).first()
    if not record:
        raise ValidationError('La hoja seleccionada no existe.')
    if markers(plan).filter(sheet_name=name).exists():
        raise ValidationError('Esta hoja está asignada a un botón. Elija otra hoja para el listado.')
    if record.is_listing and not record.is_primary:
        raise ValidationError('Esta hoja ya es un listado adicional.')
    document.plan_sheets.filter(is_primary=True).exclude(pk=record.pk).update(is_primary=False, is_listing=False, listing_order=0)
    record.is_listing, record.is_primary, record.is_protected, record.listing_order = True, True, True, 1
    record.save(update_fields=['is_listing', 'is_primary', 'is_protected', 'listing_order'])
    return record


@transaction.atomic
def add_existing_listing(plan, name, user):
    document = ensure_workbook(plan, user)
    record = document.plan_sheets.filter(name=name, is_listing=False).first()
    if not record or markers(plan).filter(sheet_name=name).exists():
        raise ValidationError('Elija una hoja libre que no esté asignada a un botón.')
    number = max([0] + list(document.plan_sheets.filter(is_listing=True).values_list('listing_order', flat=True))) + 1
    content, title = rename_sheet(document.content, record.name, 'Listado' if number == 1 else f'Listado motores {number}')
    store(document, content, user)
    record.name, record.is_listing, record.listing_order = title, True, number
    record.is_primary = number == 1
    if not record.is_protected:
        record.created_by = user
    record.save(update_fields=['name', 'is_listing', 'is_primary', 'listing_order', 'created_by'])
    return record


@transaction.atomic
def rename_listing(plan, record_id, name, user):
    document = ensure_workbook(plan, user)
    record = document.plan_sheets.filter(pk=record_id, is_listing=True).first()
    if not record:
        raise ValidationError('El listado ya no existe en este plano.')
    if not isinstance(name, str) or not name.strip():
        raise ValidationError('Escriba un nombre para el listado.')
    name = name.strip()
    if len(name) > 31:
        raise ValidationError('El nombre del listado admite hasta 31 caracteres.')
    if any(char in '\\/*?:[]' or ord(char) < 32 for char in name) or name.startswith("'") or name.endswith("'"):
        raise ValidationError('El nombre no puede contener \\ / * ? : [ ] ni comenzar o terminar con una comilla simple.')
    if any(other.casefold() == name.casefold() for other in sheet_names(document.content) if other != record.name):
        raise ValidationError('Ya existe una hoja con ese nombre. Elija otro nombre para el listado.')
    if record.name == name:
        return record
    content, title = rename_sheet(document.content, record.name, name)
    store(document, content, user)
    record.name = title
    record.save(update_fields=['name'])
    return record


@transaction.atomic
def delete_listing(plan, record_id, user):
    document = ensure_workbook(plan, user)
    record = document.plan_sheets.filter(pk=record_id, is_listing=True).first()
    if not record:
        raise ValidationError('El listado ya no existe en este plano.')
    if not can_delete_listing(record, user, plan):
        raise PermissionError('Necesitas edición total para eliminar un listado.')
    if markers(plan).filter(sheet_name=record.name).exists():
        raise ValidationError('La hoja está asignada a un botón y no puede eliminarse.')
    if len(sheet_names(document.content)) == 1:
        store(document, empty_workbook(), user)
        record.delete()
        PlanWorkbookSheet.objects.create(workbook=document, name=EMPTY_SHEET, created_by=user)
        return
    store(document, remove_sheet(document.content, record.name), user)
    record.delete()
    if record.is_primary:
        first = document.plan_sheets.filter(is_listing=True).first()
        if first:
            first.is_primary = True
            first.save(update_fields=['is_primary'])


def selected_motor_document(document, name):
    row = document.plan_sheets.filter(name=name, is_listing=False).first()
    if not row:
        if not name or name not in sheet_names(document.content) or document.plan_sheets.filter(name=name, is_listing=True).exists():
            raise ValidationError('Seleccione una hoja de motor del plano.')
        content = single_sheet(document.content, name)
        return WorkbookDocument(name=f'{name}.xlsx', content=content, is_motor=True)
    content = write_sheet_origins(single_sheet(document.content, name), {name: row.origin_uuid} if row.origin_uuid else {})
    return WorkbookDocument(name=f'{name}.xlsx', content=content,
        is_motor=True, origin_uuid=row.origin_uuid)


def known_sheet(content, name):
    fingerprint, filled = sheet_identity(content, name)
    return SavedMotor.objects.filter(data_fingerprint=fingerprint).first() if filled else None
