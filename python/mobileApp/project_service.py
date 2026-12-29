"""Portable projects: original plan + marker positions + exact XLSX documents."""

from io import BytesIO
import json
import hashlib
import math
from pathlib import Path, PurePosixPath
from uuid import UUID, uuid4
from zipfile import ZipFile, ZIP_DEFLATED, ZIP_STORED, BadZipFile
from zlib import error as ZlibError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from pypdf import PdfReader

from .authorization import plan_owner_username
from .models import ButtonCategory, PdfMarker, PdfPlan, Plan, WorkbookDocument, PlanWorkbookSheet, SavedProject

MAX_PLAN_BUTTONS = 5_000

MAX_PROJECT_BYTES = 100 * 1024 * 1024
MAX_PROJECT_UNPACKED = 250 * 1024 * 1024


def plan_model(kind):
    if kind not in ('pdf', 'dxf'):
        raise ValidationError('El formato del plano debe ser PDF o DXF.')
    return PdfPlan if kind == 'pdf' else Plan


def open_plan_source(kind, plan):
    """Use the saved original when a deployment has lost the media file."""
    if plan.source:
        try:
            return plan.source.open('rb')
        except FileNotFoundError:
            pass
    record = SavedProject.objects.filter(**{'pdf_plan_id' if kind == 'pdf' else 'cad_plan_id': plan.draft_of_id or plan.pk}).only('content').first()
    try:
        saved = record.content if record else b''
    except OSError:
        saved = b''
    if saved and len(saved) <= MAX_PROJECT_BYTES:
        try:
            with ZipFile(BytesIO(bytes(saved))) as archive:
                if archive.getinfo('manifest.json').file_size > 8 * 1024 * 1024:
                    raise ValueError('Manifest too large')
                manifest = json.loads(archive.read('manifest.json'))
                path = f'plan/source.{kind}'
                if (not isinstance(manifest, dict) or manifest.get('format') != 'motor-plan-project'
                        or type(manifest.get('version')) is not int or manifest['version'] not in (1, 2, 3)
                        or manifest.get('kind') != kind or manifest.get('source') != path):
                    raise ValueError('Invalid source reference')
                info = archive.getinfo(path)
                if not 0 < info.file_size <= settings.PLAN_UPLOAD_MAX_BYTES:
                    raise ValueError('Invalid source size')
                # Read only the known member; never extract archive paths.
                with archive.open(info) as member:
                    source = member.read(settings.PLAN_UPLOAD_MAX_BYTES + 1)
                if len(source) != info.file_size or (kind == 'pdf' and not source.startswith(b'%PDF-')):
                    raise ValueError('Invalid original')
                return BytesIO(source)
        except (BadZipFile, KeyError, ValueError, TypeError, OSError, RuntimeError, NotImplementedError, EOFError, ZlibError):
            pass
    if kind == 'pdf' and getattr(plan, 'cloud_origin', ''):
        try:
            from android_runtime import cloud as remote_cloud, engine as android_engine, pdf_cache
        except ImportError:
            remote_cloud = android_engine = pdf_cache = None
        if remote_cloud is not None and android_engine is not None and pdf_cache is not None:
            company_id = ((android_engine.principal or {}).get('user') or {}).get('company_id')
            cached = pdf_cache.get_cached_pdf(company_id, plan.cloud_origin) if company_id else None
            if cached is not None:
                return cached.open('rb')
            if android_engine.principal:
                from tempfile import NamedTemporaryFile
                tmp_path = None
                try:
                    with NamedTemporaryFile(suffix='.pdf', delete=False) as tmp:
                        tmp_path = Path(tmp.name)
                    remote_cloud.request('/files/' + plan.cloud_origin, output=tmp_path)
                    data = tmp_path.read_bytes()
                    if not data.startswith(b'%PDF-'):
                        raise OSError('El archivo recibido no es un PDF válido.')
                    if company_id:
                        pdf_cache.put_cached_pdf(company_id, plan.cloud_origin, data)
                    return BytesIO(data)
                except remote_cloud.CloudError as exc:
                    if getattr(exc, 'status', 0) == 404:
                        raise ValidationError('El archivo original del plano fue eliminado de la nube.', code='plan_source_missing') from exc
                    raise OSError(str(exc)) from exc
                finally:
                    if tmp_path is not None:
                        tmp_path.unlink(missing_ok=True)
    raise ValidationError('El archivo original del plano no está disponible y no hay una copia válida en el proyecto guardado. Vuelva a importar el plano.', code='plan_source_missing')


def build_project_manifest(plan, *, document=None):
    from .button_descriptions import TemplateReader, snapshot_details
    from .display_settings import clean_display
    from .maintenance import export_schedule
    from .plan_workbook import _cached_sheet_names, ensure_workbook

    if document is None:
        document = ensure_workbook(plan)
    indexed = {row.name: row for row in document.plan_sheets.all()}
    rows = [indexed[name] for name in _cached_sheet_names(document) if name in indexed]
    marker_rows = list(plan.markers.select_related('category').order_by('pk'))
    if any(item.show_description or item.descriptions is not None for item in marker_rows):
        with TemplateReader(document) as reader:
            markers = [{
                'page': item.page, 'x': item.x, 'y': item.y, 'label': item.label,
                'has_area': getattr(item, 'has_area', False),
                'area_radius_x': getattr(item, 'area_radius_x', None),
                'area_radius_y': getattr(item, 'area_radius_y', None),
                'area_color': getattr(item, 'area_color', 'rgba(59, 130, 246, 0.25)'),
                'workbook': 'w1' if item.sheet_name else None, 'sheet': item.sheet_name,
                **({'sector_id': item.sector_id} if item.sector_id is not None else {}),
                **category_data(item), **snapshot_details(item, reader), **export_schedule(item),
            } for item in marker_rows]
    else:
        markers = [{
            'page': item.page, 'x': item.x, 'y': item.y, 'label': item.label,
            'has_area': getattr(item, 'has_area', False),
            'area_radius_x': getattr(item, 'area_radius_x', None),
            'area_radius_y': getattr(item, 'area_radius_y', None),
            'area_color': getattr(item, 'area_color', 'rgba(59, 130, 246, 0.25)'),
            'workbook': 'w1' if item.sheet_name else None, 'sheet': item.sheet_name,
            **({'sector_id': item.sector_id} if item.sector_id is not None else {}),
            **category_data(item), **snapshot_details(item, None), **export_schedule(item),
        } for item in marker_rows]
    manifest = {
        'format': 'motor-plan-project', 'version': 3, 'kind': 'pdf', 'name': plan.name,
        'auto_save': bool(plan.auto_save),
        'display_settings': clean_display(plan.display_settings),
        'sectors': plan.sectors,
        'owner_username': plan_owner_username(plan),
        'source': 'plan/source.pdf', 'markers': markers, 'workbook': 'w1',
        'workbook_mode': document.plan_mode,
        'listing': 'w1' if any(row.is_listing for row in rows) else None,
        'listing_name': document.name,
        'sheets': [{'name': row.name, 'is_listing': row.is_listing, 'is_primary': row.is_primary, 'is_protected': row.is_protected,
                    'listing_order': row.listing_order, 'origin_uuid': str(row.origin_uuid) if row.origin_uuid else None} for row in rows],
        'workbooks': [{'key': 'w1', 'name': document.name, 'path': 'workbooks/w1.xlsx', 'origin_uuid': None}],
    }
    return manifest, document, marker_rows


def export_project(kind, plan, *, source=None):
    from .display_settings import clean_display
    from .button_descriptions import TemplateReader, snapshot_details
    from .maintenance import export_schedule
    from .plan_workbook import ensure_workbook
    from .xlsx_package import sheet_names
    if kind == 'pdf':
        manifest, document, marker_rows = build_project_manifest(plan)
        markers = marker_rows
    else:
        document = ensure_workbook(plan)
        indexed = {row.name: row for row in document.plan_sheets.all()}
        rows = [indexed[name] for name in sheet_names(document.content) if name in indexed]
        with TemplateReader(document) as reader:
            markers = [{'entity_key': item.entity_key, 'name': item.name, 'x': item.x, 'y': item.y, 'z': item.z,
                    'workbook': 'w1' if item.sheet_name else None, 'sheet': item.sheet_name,
                    **({'sector_id': item.sector_id} if item.sector_id is not None else {}),
                    **category_data(item), **snapshot_details(item, reader), **export_schedule(item)}
                       for item in plan.motors.select_related('category')]
        manifest = {
            'format': 'motor-plan-project', 'version': 3, 'kind': kind, 'name': plan.name,
            'auto_save': bool(plan.auto_save),
            'display_settings': clean_display(plan.display_settings),
            'sectors': plan.sectors,
            'owner_username': plan_owner_username(plan),
            'source': f'plan/source.{kind}', 'markers': markers, 'workbook': 'w1',
            'workbook_mode': document.plan_mode,
            'listing': 'w1' if any(row.is_listing for row in rows) else None,
            'listing_name': document.name,
            'sheets': [{'name': row.name, 'is_listing': row.is_listing, 'is_primary': row.is_primary, 'is_protected': row.is_protected,
                        'listing_order': row.listing_order, 'origin_uuid': str(row.origin_uuid) if row.origin_uuid else None} for row in rows],
            'workbooks': [{'key': 'w1', 'name': document.name, 'path': 'workbooks/w1.xlsx', 'origin_uuid': None}],
        }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False).encode('utf-8')
    content = bytes(document.content)
    if source is None:
        with open_plan_source(kind, plan) as stream:
            source = stream.read()
    if len(markers) > MAX_PLAN_BUTTONS or len(manifest_bytes) > 8 * 1024 * 1024 or len(source) + len(content) + len(manifest_bytes) > MAX_PROJECT_UNPACKED:
        raise ValidationError('El proyecto supera el tamaño transportable permitido.')
    output = BytesIO()
    with ZipFile(output, 'w', compression=ZIP_DEFLATED, compresslevel=1) as archive:
        archive.writestr('manifest.json', manifest_bytes, compress_type=ZIP_DEFLATED, compresslevel=1)
        source_compression = ZIP_STORED if kind == 'pdf' else ZIP_DEFLATED
        archive.writestr(manifest['source'], source, compress_type=source_compression)
        archive.writestr('workbooks/w1.xlsx', content, compress_type=ZIP_STORED)
    result = output.getvalue()
    if len(result) > MAX_PROJECT_BYTES:
        raise ValidationError('El proyecto supera el tamaño máximo de 100 MB.')
    return result


def category_data(button):
    if not button.category_id:
        return {}
    return {'category_id': str(button.category_id), 'category_name': button.category.name}


def validate_pdf_source(content):
    try:
        if not content.startswith(b'%PDF-'):
            raise ValueError
        reader = PdfReader(BytesIO(content), strict=False)
        if reader.is_encrypted or not 1 <= len(reader.pages) <= 1000:
            raise ValueError
        pages = []
        for page in reader.pages:
            width, height = float(page.cropbox.width), float(page.cropbox.height)
            if not all(math.isfinite(value) and value > 0 for value in (width, height)):
                raise ValueError
            if int(page.rotation or 0) % 180:
                width, height = height, width
            pages.append({'width': width, 'height': height})
        return pages
    except Exception as exc:
        raise ValidationError('El proyecto no contiene un PDF válido sin contraseña.') from exc


def finite(value):
    return type(value) in (int, float) and math.isfinite(value) and abs(value) <= 1e15


@transaction.atomic
def create_offline_pdf(upload, user, draft_json, files):
    from .button_descriptions import imported_details
    from .display_settings import clean_display
    from .maintenance import clean_schedule
    from .pdf_views import validated_marker
    from .plan_workbook import add_listing, initialize_button
    from .sectors import clean_sectors, validate_button_sector

    if Path(upload.name).suffix.lower() != '.pdf' or not 0 < upload.size <= settings.PLAN_UPLOAD_MAX_BYTES:
        raise ValidationError('Seleccione un PDF con contenido y de hasta 20 MB.')
    try:
        draft = json.loads(draft_json)
    except (TypeError, ValueError) as exc:
        raise ValidationError('El borrador no contiene datos válidos.') from exc
    if not isinstance(draft, dict):
        raise ValidationError('El borrador no contiene datos válidos.')
    name = draft.get('name', upload.name)
    if not isinstance(name, str) or not name.strip() or len(name) > 255:
        raise ValidationError('El nombre del plano no es válido.')
    markers = draft.get('markers', [])
    if not isinstance(markers, list) or len(markers) > MAX_PLAN_BUTTONS:
        raise ValidationError('La lista de botones del plano no es válida.')
    pages = validate_pdf_source(upload.read())
    upload.seek(0)
    sectors = clean_sectors(draft.get('sectors', []), pages=len(pages))
    for sector in sectors:
        if not sector.get('created_by'):
            sector['created_by'] = user.get_username()
    display_settings = clean_display(draft.get('display_settings', {}))
    plan = PdfPlan(name=name.strip(), size=upload.size, pages=pages, sectors=sectors,
                   display_settings=display_settings, imported_by=user, owner_username=user.get_username(), auto_save=True)
    plan.save()
    listing = files.get('listing')
    if listing is not None:
        add_listing(plan, user, listing)
    categories = list(ButtonCategory.objects.values_list('id', 'name'))
    category_ids = {str(identifier): identifier for identifier, _ in categories}
    category_names = {name.casefold(): identifier for identifier, name in categories}
    for index, item in enumerate(markers):
        if not isinstance(item, dict):
            raise ValidationError('La lista de botones del plano no es válida.')
        values = validated_marker(plan, item)
        details = imported_details(item)
        schedule = clean_schedule(item.get('maintenance')) if item.get('maintenance') is not None else {}
        if schedule.get('next_maintenance') is not None:
            schedule.update(button_creator=user.get_username(), maintenance_key=uuid4())
        category_key = str(item['category_id']) if item.get('category_id') is not None else ''
        category_id = category_ids.get(category_key) or category_names.get((item.get('category_name') or '').casefold())
        sector_id = validate_button_sector(plan, item.get('sector_id'), values['page'], (values['x'], values['y']))
        marker = PdfMarker.objects.create(plan=plan, sector_id=sector_id, category_id=category_id,
                                          **values, **details, **schedule)
        sheet = files.get(f'marker_{index}')
        initialize_button(marker, user, 'upload' if sheet is not None else 'blank', sheet)
    plan.source.save(upload.name, upload)
    return plan


def import_shared_project(plan, source, markers, books, manifest, user, *, restore_maintenance=False):
    from .sectors import button_sector, clean_sectors
    plan.auto_save = True
    plan.sectors = clean_sectors(manifest.get('sectors', []), pages=len(plan.pages))
    from .button_descriptions import imported_details
    from .display_settings import clean_display
    from .maintenance import import_schedule, keep_approved_date
    plan.display_settings = clean_display(manifest.get('display_settings', {}))
    key = manifest.get('workbook')
    if not isinstance(key, str) or key not in books or len(books) != 1:
        raise ValidationError('El proyecto debe contener un único Excel del plano.')
    info = books[key]
    specs = manifest.get('sheets')
    if not isinstance(specs, list) or not specs or len(specs) != len(info['sheets']):
        raise ValidationError('Las hojas del proyecto no coinciden con su Excel.')
    names = set()
    for row in specs:
        if not isinstance(row, dict) or not isinstance(row.get('name'), str) or row['name'] in names or row['name'] not in info['sheets']:
            raise ValidationError('Una hoja del proyecto no existe o está repetida.')
        names.add(row['name'])
        if type(row.get('is_listing')) is not bool or type(row.get('is_primary')) is not bool or (row['is_primary'] and not row['is_listing']):
            raise ValidationError('El tipo de una hoja del proyecto no es válido.')
        if type(row.get('is_protected', row['is_primary'])) is not bool:
            raise ValidationError('La protección del listado no es válida.')
        if type(row.get('listing_order')) is not int or not 0 <= row['listing_order'] <= 5001:
            raise ValidationError('El orden de los listados no es válido.')
        if row.get('origin_uuid') is not None:
            try:
                if not isinstance(row['origin_uuid'], str):
                    raise ValueError
                UUID(row['origin_uuid'])
            except (ValueError, TypeError, AttributeError) as exc:
                raise ValidationError('El origen de una hoja del motor no es válido.') from exc
    if sum(row['is_primary'] for row in specs) > 1 or manifest.get('workbook_mode') not in ('template', 'imported'):
        raise ValidationError('La configuración del Excel del plano no es válida.')
    motor_names = {row['name'] for row in specs if not row['is_listing']}
    categories = list(ButtonCategory.objects.values_list('id', 'name'))
    category_ids = {str(identifier): identifier for identifier, _ in categories}
    category_names = {name.casefold(): identifier for identifier, name in categories}
    def category_for(item):
        # Importing a project can use categories that an admin has already created.
        return category_ids.get(item.get('category_id')) or category_names.get((item.get('category_name') or '').casefold())

    details = []
    for item in markers:
        sheet = item.get('sheet')
        if not isinstance(sheet, str) or (sheet and (sheet not in motor_names or item.get('workbook') != key)) or (not sheet and item.get('workbook') is not None):
            raise ValidationError('Un botón apunta a una hoja de motor inexistente.')
        sector_id = item.get('sector_id')
        sector = button_sector(plan.sectors, sector_id, item['page'])
        details.append({'sector_id': sector['id'] if sector else sector_id,
                        **imported_details(item), **import_schedule(item, user, restore=restore_maintenance)})
    if restore_maintenance:
        from .models import LatestMaintenance

        latest = LatestMaintenance.objects.in_bulk({item['maintenance_key'] for item in details} - {None})
        for item in details:
            approved = latest.get(item['maintenance_key'])
            if approved:
                keep_approved_date(item, approved.performed_on)
    document = WorkbookDocument.objects.create(name=info['name'], content=info['content'], plan_mode=manifest['workbook_mode'], updated_by=user)
    PlanWorkbookSheet.objects.bulk_create([PlanWorkbookSheet(workbook=document, name=row['name'],
        is_listing=row['is_listing'], is_primary=row['is_primary'], listing_order=row['listing_order'],
        is_protected=row.get('is_protected', row['is_primary']), origin_uuid=row.get('origin_uuid'), created_by=user) for row in specs])
    plan.workbook = plan.listing = document
    plan.source.save('plan.pdf', SimpleUploadedFile('plan.pdf', source), save=False)
    plan.save()
    PdfMarker.objects.bulk_create([PdfMarker(plan=plan, page=item['page'], x=item['x'], y=item['y'],
        label=item.get('label', ''),
        has_area=bool(item.get('has_area', False)),
        area_radius_x=float(item['area_radius_x']) if item.get('area_radius_x') not in (None, '') else None,
        area_radius_y=float(item['area_radius_y']) if item.get('area_radius_y') not in (None, '') else None,
        area_color=(item.get('area_color')[:50] if isinstance(item.get('area_color'), str) and item.get('area_color') else 'rgba(59, 130, 246, 0.25)'),
        workbook=document, sheet_name=item['sheet'], category_id=category_for(item), **detail) for item, detail in zip(markers, details)])
    return 'pdf', plan


def import_downloaded_project(manifest, source, book_content, user, *, restore_maintenance=False):
    """Validate and import downloaded PDF + XLSX bytes directly without a ZIP roundtrip."""
    from .views import validate_excel

    if not isinstance(manifest, dict) or manifest.get('format') != 'motor-plan-project' or manifest.get('version') != 3:
        raise ValidationError('El archivo no es un proyecto compatible de esta aplicación.')
    if manifest.get('kind') != 'pdf':
        raise ValidationError('Solo se pueden importar proyectos que contienen un plano PDF.')
    name = manifest.get('name')
    if not isinstance(name, str) or not name.strip() or len(name) > 255:
        raise ValidationError('El nombre del proyecto no es válido.')
    if manifest.get('source') != 'plan/source.pdf':
        raise ValidationError('La referencia al plano no es válida.')
    if not source or len(source) > settings.PLAN_UPLOAD_MAX_BYTES:
        raise ValidationError('El plano del proyecto supera 20 MB.')
    pages = validate_pdf_source(source)
    specifications = manifest.get('workbooks')
    if not isinstance(specifications, list) or len(specifications) != 1:
        raise ValidationError('La lista de Excel del proyecto no es válida.')
    spec = specifications[0]
    if not isinstance(spec, dict) or not isinstance(spec.get('key'), str) or not spec['key'].isalnum() or len(spec['key']) > 32:
        raise ValidationError('Una referencia de Excel no es válida o está repetida.')
    path, filename = spec.get('path'), spec.get('name')
    if path != f"workbooks/{spec['key']}.xlsx" or not isinstance(filename, str) or not filename.lower().endswith('.xlsx') or len(filename) > 255:
        raise ValidationError('El archivo Excel del proyecto no es válido.')
    if not book_content or len(book_content) > MAX_PROJECT_BYTES:
        raise ValidationError('Un Excel del proyecto supera el límite permitido.')
    sheets = validate_excel(SimpleUploadedFile(filename, book_content), max_bytes=MAX_PROJECT_BYTES, fast=True)
    origin = UUID(str(spec['origin_uuid'])) if spec.get('origin_uuid') else None
    books = {spec['key']: {'name': filename, 'content': book_content, 'sheets': sheets, 'origin': origin}}
    markers = manifest.get('markers')
    if not isinstance(markers, list) or len(markers) > MAX_PLAN_BUTTONS:
        raise ValidationError('La lista de botones del proyecto no es válida.')
    if manifest.get('listing') is not None and manifest['listing'] not in books:
        raise ValidationError('No se encontró el listado asociado al plano.')
    for marker in markers:
        if not isinstance(marker, dict) or (marker.get('workbook') is not None and marker['workbook'] not in books):
            raise ValidationError('Un botón hace referencia a un Excel inexistente.')
        if marker.get('workbook_name') is not None and (not isinstance(marker['workbook_name'], str) or len(marker['workbook_name']) > 255):
            raise ValidationError('El nombre de una ficha no es válido.')
        if marker.get('category_id') is not None and not isinstance(marker['category_id'], str):
            raise ValidationError('La categoría de un botón no es válida.')
        if marker.get('category_name') is not None and (not isinstance(marker['category_name'], str) or len(marker['category_name']) > 80):
            raise ValidationError('El nombre de la categoría de un botón no es válido.')
        if type(marker.get('page')) is not int or not 1 <= marker['page'] <= len(pages) or any(not finite(marker.get(key)) or not 0 <= marker[key] <= 1 for key in ('x', 'y')):
            raise ValidationError('Un botón PDF tiene página o coordenadas no válidas.')
        if not isinstance(marker.get('label', ''), str) or len(marker.get('label', '')) > 120:
            raise ValidationError('El nombre de un botón no es válido.')
        if 'has_area' in marker and marker['has_area'] is not None and type(marker['has_area']) is not bool:
            raise ValidationError('El área de un botón no es válida.')
        for radius_key in ('area_radius_x', 'area_radius_y'):
            rv = marker.get(radius_key)
            if rv not in (None, ''):
                if type(rv) not in (int, float) or not finite(rv) or not 0 < rv <= 1:
                    raise ValidationError('El radio del área de un botón no es válido.')
        area_color = marker.get('area_color')
        if area_color is not None and (not isinstance(area_color, str) or len(area_color) > 50):
            raise ValidationError('El color del área de un botón no es válido.')

    plan = PdfPlan(name=name, size=len(source), imported_by=user, owner_username=user.get_username(), pages=pages, auto_save=True)
    try:
        return import_shared_project(plan, source, markers, books, manifest, user, restore_maintenance=restore_maintenance)
    except Exception:
        if plan.source:
            plan.source.delete(save=False)
        raise


def import_project(upload, user, *, restore_maintenance=False):
    from .views import validate_excel
    if not upload.size or upload.size > MAX_PROJECT_BYTES or Path(upload.name).suffix.lower() != '.planproj':
        raise ValidationError('Seleccione un proyecto .planproj de hasta 100 MB.')
    try:
        with ZipFile(upload) as archive:
            entries = archive.infolist()
            names = [entry.filename for entry in entries]
            if len(entries) > MAX_PLAN_BUTTONS + 3 or len(names) != len(set(names)) or sum(entry.file_size for entry in entries) > MAX_PROJECT_UNPACKED:
                raise ValidationError('El proyecto contiene demasiados archivos o es demasiado grande.')
            if any('\\' in name or PurePosixPath(name).is_absolute() or '..' in PurePosixPath(name).parts for name in names):
                raise ValidationError('El proyecto contiene rutas no válidas.')
            if archive.getinfo('manifest.json').file_size > 8 * 1024 * 1024:
                raise ValidationError('El índice del proyecto es demasiado grande.')
            manifest = json.loads(archive.read('manifest.json'))
            if not isinstance(manifest, dict) or manifest.get('format') != 'motor-plan-project' or type(manifest.get('version')) is not int or manifest['version'] not in (1, 2, 3):
                raise ValidationError('El archivo no es un proyecto compatible de esta aplicación.')
            if manifest.get('kind') != 'pdf':
                raise ValidationError('Solo se pueden importar proyectos que contienen un plano PDF.')
            name = manifest.get('name')
            if not isinstance(name, str) or not name.strip() or len(name) > 255:
                raise ValidationError('El nombre del proyecto no es válido.')
            if manifest.get('source') != 'plan/source.pdf':
                raise ValidationError('La referencia al plano no es válida.')
            if archive.getinfo(manifest['source']).file_size > settings.PLAN_UPLOAD_MAX_BYTES:
                raise ValidationError('El plano del proyecto supera 20 MB.')
            source = archive.read(manifest['source'])
            pages = validate_pdf_source(source)
            specifications = manifest.get('workbooks')
            if not isinstance(specifications, list) or len(specifications) > MAX_PLAN_BUTTONS + 1:
                raise ValidationError('La lista de Excel del proyecto no es válida.')
            books = {}
            allowed = {'manifest.json', manifest['source']}
            for spec in specifications:
                if not isinstance(spec, dict) or not isinstance(spec.get('key'), str) or not spec['key'].isalnum() or len(spec['key']) > 32 or spec['key'] in books:
                    raise ValidationError('Una referencia de Excel no es válida o está repetida.')
                path, filename = spec.get('path'), spec.get('name')
                if path != f"workbooks/{spec['key']}.xlsx" or not isinstance(filename, str) or not filename.lower().endswith('.xlsx') or len(filename) > 255:
                    raise ValidationError('El archivo Excel del proyecto no es válido.')
                if archive.getinfo(path).file_size > (MAX_PROJECT_BYTES if manifest['version'] == 3 else settings.PLAN_UPLOAD_MAX_BYTES):
                    raise ValidationError('Un Excel del proyecto supera 20 MB.')
                content = archive.read(path)
                sheets = validate_excel(SimpleUploadedFile(filename, content), max_bytes=MAX_PROJECT_BYTES if manifest['version'] == 3 else None)
                origin = UUID(str(spec['origin_uuid'])) if spec.get('origin_uuid') else None
                books[spec['key']] = {'name': filename, 'content': content, 'sheets': sheets, 'origin': origin}
                allowed.add(path)
            if set(names) != allowed:
                raise ValidationError('El proyecto contiene archivos ajenos a su índice.')
            markers = manifest.get('markers')
            if not isinstance(markers, list) or len(markers) > MAX_PLAN_BUTTONS:
                raise ValidationError('La lista de botones del proyecto no es válida.')
            if manifest.get('listing') is not None and manifest['listing'] not in books:
                raise ValidationError('No se encontró el listado asociado al plano.')
            for marker in markers:
                if not isinstance(marker, dict) or (marker.get('workbook') is not None and marker['workbook'] not in books):
                    raise ValidationError('Un botón hace referencia a un Excel inexistente.')
                if marker.get('workbook_name') is not None and (not isinstance(marker['workbook_name'], str) or len(marker['workbook_name']) > 255):
                    raise ValidationError('El nombre de una ficha no es válido.')
                if marker.get('category_id') is not None and not isinstance(marker['category_id'], str):
                    raise ValidationError('La categoría de un botón no es válida.')
                if marker.get('category_name') is not None and (not isinstance(marker['category_name'], str) or len(marker['category_name']) > 80):
                    raise ValidationError('El nombre de la categoría de un botón no es válido.')
                if type(marker.get('page')) is not int or not 1 <= marker['page'] <= len(pages) or any(not finite(marker.get(key)) or not 0 <= marker[key] <= 1 for key in ('x', 'y')):
                    raise ValidationError('Un botón PDF tiene página o coordenadas no válidas.')
                if not isinstance(marker.get('label', ''), str) or len(marker.get('label', '')) > 120:
                    raise ValidationError('El nombre de un botón no es válido.')
                if 'has_area' in marker and marker['has_area'] is not None and type(marker['has_area']) is not bool:
                    raise ValidationError('El área de un botón no es válida.')
                for radius_key in ('area_radius_x', 'area_radius_y'):
                    rv = marker.get(radius_key)
                    if rv not in (None, ''):
                        if type(rv) not in (int, float) or not finite(rv) or not 0 < rv <= 1:
                            raise ValidationError('El radio del área de un botón no es válido.')
                area_color = marker.get('area_color')
                if area_color is not None and (not isinstance(area_color, str) or len(area_color) > 50):
                    raise ValidationError('El color del área de un botón no es válido.')
    except ValidationError:
        raise
    except (BadZipFile, KeyError, ValueError, TypeError, OSError, RuntimeError, UnicodeError, EOFError, ZlibError) as exc:
        raise ValidationError('El proyecto está dañado o incompleto.') from exc

    plan = PdfPlan(name=name, size=len(source), imported_by=user, owner_username=user.get_username(), pages=pages, auto_save=True)
    if manifest['version'] == 3:
        try:
            return import_shared_project(plan, source, markers, books, manifest, user, restore_maintenance=restore_maintenance)
        except Exception:
            if plan.source:
                plan.source.delete(save=False)
            raise
    try:
        with transaction.atomic():
            from .motor_service import resolve_origin, stamp_origin, read_origin, template_bytes
            listing_key = manifest.get('listing')
            if listing_key:
                info = books[listing_key]
                plan.listing = WorkbookDocument.objects.create(name=str(manifest.get('listing_name') or info['name'])[:255], content=info['content'], updated_by=user)
            for info in books.values():
                info['origin'] = resolve_origin(info['content'], info['origin'])
                if info['origin'] and read_origin(info['content']) != info['origin']:
                    info['content'] = stamp_origin(info['content'], info['origin'])
            documents = WorkbookDocument.objects.bulk_create([
                WorkbookDocument(name=item.get('workbook_name') or (books[item['workbook']]['name'] if item.get('workbook') else f'Motor {index+1}.xlsx'),
                    content=books[item['workbook']]['content'] if item.get('workbook') else template_bytes(),
                    origin_uuid=books[item['workbook']]['origin'] if item.get('workbook') else None, is_motor=True, updated_by=user)
                for index, item in enumerate(markers)
            ])
            plan.source.save('plan.pdf', SimpleUploadedFile('plan.pdf', source), save=False)
            plan.save()
            PdfMarker.objects.bulk_create([PdfMarker(plan=plan, page=item['page'], x=item['x'], y=item['y'], label=item.get('label', ''), workbook=documents[index]) for index, item in enumerate(markers)])
    except Exception:
        if plan.source:
            plan.source.delete(save=False)
        raise
    return 'pdf', plan
