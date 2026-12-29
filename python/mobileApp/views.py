import json
import math
from io import BytesIO
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree
from zipfile import ZipFile

from django.conf import settings
from django.contrib.auth import login as django_login, logout as django_logout
from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, render
from django.middleware.csrf import get_token
from django.urls import reverse
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .access import api_permissions, capabilities, visible_plans
from .models import Motor, Plan, WorkbookDocument, SavedMotor


@ensure_csrf_cookie
@never_cache
def index(request):
    # A fresh page must not load cached scripts from an older interface whose
    # controls differ from those expected by the current drawing workflows.
    from .pwa import asset_version
    from .company_brand import brand_context, product_brand
    from .tenant_runtime import workspace
    version = asset_version()
    product = product_brand(version)
    company = workspace.get()
    user = getattr(request, 'user', None)
    brand = (company.brand if company else brand_context()) if user and user.is_authenticated and user.is_active else product
    return render(request, 'mobileApp/index.html', {'asset_version': version, 'product_appearance': product, **brand})


def session_data(request):
    user = request.user
    from .accounts import application_role
    from .company_access import current_account
    from .tenant_runtime import offline_user_id, workspace
    from .company_brand import brand_context, product_brand
    from .pwa import asset_version
    company = workspace.get()
    signed_in = user.is_authenticated and user.is_active
    appearance = (company.brand if company else brand_context()) if signed_in else product_brand(asset_version())
    profile = getattr(user, 'app_profile', None) if signed_in else None
    return {
        'user': {
            'id': offline_user_id(request), 'username': user.get_username(),
            'display_name': user.get_full_name() or user.get_username(),
            'company_id': company.company_id if company else None,
            'appearance': appearance,
            'role': application_role(user),
            'primary_administrator': bool(profile and profile.is_primary_administrator),
            'rut': profile.rut if profile else '',
            'permissions': capabilities(user),
        } if signed_in else None,
        'csrf_token': get_token(request),
        'appearance': appearance,
        'company_url': reverse('company_home') if current_account(request) else None,
    }


@require_GET
@ensure_csrf_cookie
@never_cache
def auth_session(request):
    return JsonResponse(session_data(request))


@require_POST
@never_cache
def auth_login(request):
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeError):
        return JsonResponse({'error': 'Solicitud de acceso no válida.'}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({'error': 'Ingrese su RUT y contraseña.'}, status=400)
    identifier = data.get('rut', data.get('username'))
    password = data.get('password')
    if not isinstance(identifier, str) or not identifier.strip() or not isinstance(password, str):
        return JsonResponse({'error': 'Ingrese su RUT y contraseña.'}, status=400)
    from .accounts import local_user_for_rut, normalize_rut
    from . import shared_accounts
    from .cloud_projects import CloudUnavailable
    try:
        rut = normalize_rut(identifier)
    except ValidationError:
        return JsonResponse({'error': 'Ingrese un RUT válido con su dígito verificador.'}, status=401)
    local_user = local_user_for_rut(rut)
    local_profile = getattr(local_user, 'app_profile', None)
    if local_user is None:
        from .company_access import sign_in
        if sign_in(request, rut, password):
            return JsonResponse(session_data(request))
    # Legacy accounts, including the primary admin, have local credentials.
    # Only shared or unknown identities need a cloud refresh before authentication.
    if shared_accounts.enabled() and (local_user is None or (local_profile and local_profile.cloud_id)):
        try:
            local_user = shared_accounts.sync_login(rut)
        except (CloudUnavailable, ValidationError) as exc:
            return JsonResponse({'error': str(exc)}, status=503)
    if local_user is None:
        return JsonResponse({'error': 'RUT o contraseña incorrectos, o cuenta inactiva.'}, status=401)
    form = AuthenticationForm(request, data={'username': local_user.username, 'password': password})
    if not form.is_valid():
        return JsonResponse({'error': 'RUT o contraseña incorrectos, o cuenta inactiva.'}, status=401)
    from .tenant_runtime import legacy_workspace_disabled
    if legacy_workspace_disabled():
        return JsonResponse({'error': 'La empresa asociada a esta cuenta ya no está disponible.'}, status=403)
    from .company_access import SESSION_KEY
    request.session.pop(SESSION_KEY, None)
    django_login(request, form.get_user())
    return JsonResponse(session_data(request))


@require_POST
@never_cache
def auth_logout(request):
    if request.session.session_key:
        from .models import DevicePushSubscription
        DevicePushSubscription.objects.filter(session_key=request.session.session_key).delete()
    django_logout(request)
    return JsonResponse(session_data(request))


def motor_data(motor, *, plan_workbook=None, plan_sheet_names=None):
    from .maintenance import schedule_data
    from .plan_workbook import resolve_button_workbook, source_workbook_data

    excel = None
    document, sheet_name, is_source = resolve_button_workbook(
        motor, plan_workbook=plan_workbook, plan_sheet_names=plan_sheet_names,
    )
    if is_source:
        excel = source_workbook_data(motor, reverse('motor_excel', args=[motor.pk]))
        excel['url'] = excel['download_url']
    elif document is not None:
        # Imported here because the PDF API also uses validate_excel.
        from .pdf_views import workbook_data
        excel = workbook_data(document, sheets=False, sheet_name=sheet_name)
        excel['sheets'] = [sheet_name] if sheet_name else motor.excel_sheets
        excel['url'] = excel['download_url']
        excel['preview_url'] = reverse('motor_excel_preview', args=[motor.pk])
    elif motor.excel:
        excel = {
            'name': motor.excel_name, 'sheets': motor.excel_sheets,
            'url': reverse('motor_excel_download', args=[motor.pk]),
            'preview_url': reverse('motor_excel_preview', args=[motor.pk]),
            'metadata_url': reverse('motor_workbook_metadata', args=[motor.pk]),
        }
    return {
        'id': motor.pk, 'name': motor.name,
        'entity_key': motor.entity_key,
        'sheet_name': motor.sheet_name if is_source else (sheet_name or motor.sheet_name),
        'button_color': motor.button_color, 'show_description': motor.show_description,
        'maintenance': schedule_data(motor),
        'maintenance_required': motor.maintenance_required,
        'has_maintenance_defects': bool(motor.maintenance_defects),
        'has_unscheduled_maintenance_result': motor.has_unscheduled_maintenance_result,
        'has_area': motor.has_area, 'area_shape': motor.area_shape,
        'button_scale': motor.button_scale,
        'sector_id': motor.sector_id,
        'area_radius_x': motor.area_radius_x, 'area_radius_y': motor.area_radius_y,
        'details_url': reverse('button_details', args=['dxf', motor.pk]),
        '_plan_button': True,
        'source_sheet': motor.source_sheet,
        'category_id': motor.category_id,
        'category_name': motor.category.name if motor.category_id else '',
        'x': motor.x, 'y': motor.y, 'z': motor.z,
        'svg_x': motor.svg_x, 'svg_y': motor.svg_y, 'svg_bounds': motor.svg_bounds,
        'excel': excel,
        'assign_url': reverse('motor_excel', args=[motor.pk]),
        'move_url': reverse('move_cad_marker', args=[motor.pk]),
        'delete_url': reverse('delete_cad_marker', args=[motor.pk]),
    }


def plan_data(plan, detail=False):
    document = plan.workbook if plan.workbook_id else None
    data = {
        'id': plan.pk, 'name': plan.name, 'size': plan.size,
        'date': plan.imported_at.isoformat(),
        'motor_keyword': settings.DXF_MOTOR_KEYWORD,
        'detail_url': reverse('plan_detail', args=[plan.pk]),
        'svg_url': reverse('plan_svg', args=[plan.pk]),
        'markers_url': reverse('create_cad_marker', args=[plan.pk]),
        'update_url': reverse('update_plan', args=[plan.pk]),
        'delete_url': reverse('delete_plan', args=[plan.pk]),
    }
    from .project_views import project_plan_data
    data.update(project_plan_data('dxf', plan, document, detail=detail))
    if detail:
        plan_sheet_names = (
            {row['name'] for row in data.get('sheet_options', []) if not row.get('is_listing')}
            if document is not None and not data.get('workbook_error') else None
        )
        data['motors'] = [
            motor_data(motor, plan_workbook=document, plan_sheet_names=plan_sheet_names)
            for motor in plan.motors.select_related('workbook', 'category', 'source_workbook').defer('workbook__content', 'source_workbook__content')
        ]
    data['motor_count'] = sum(data['binding_counts'].values())
    return data


@require_GET
@api_permissions()
def plans(request):
    from .authorization import prefetch_plan_edit_keys
    from .project_views import plan_listing
    prefetch_plan_edit_keys(request.user)
    plans = visible_plans(request.user, plan_listing(Plan.objects.defer('svg')))
    return JsonResponse({'plans': [{**plan_data(plan), 'permissions': capabilities(request.user, plan)} for plan in plans]})


@require_GET
@api_permissions()
def plan_detail(request, plan_id):
    plan = get_object_or_404(Plan.objects.defer('svg'), pk=plan_id)
    if not plan.draft_of_id and not plan.auto_save:
        plan.auto_save = True
        Plan.objects.filter(pk=plan.pk, auto_save=False).update(auto_save=True)
    return JsonResponse(plan_data(plan, detail=True))


@require_GET
@api_permissions()
def plan_svg(request, plan_id):
    plan = get_object_or_404(Plan, pk=plan_id)
    response = HttpResponse(plan.svg, content_type='image/svg+xml')
    response['Content-Security-Policy'] = "default-src 'none'; style-src 'unsafe-inline'"
    response['X-Content-Type-Options'] = 'nosniff'
    return response


def validate_excel(upload, *, max_bytes=None, fast=False):
    if Path(upload.name).suffix.lower() != '.xlsx':
        raise ValidationError('Solo se admiten archivos Excel .xlsx.')
    if not upload.size or upload.size > (max_bytes or settings.PLAN_UPLOAD_MAX_BYTES):
        raise ValidationError('El Excel debe tener contenido y pesar como máximo 20 MB.')
    try:
        with ZipFile(upload) as archive:
            entries = archive.infolist()
            if len(entries) > (50000 if max_bytes else 5000) or sum(item.file_size for item in entries) > (250 if max_bytes else 100) * 1024 * 1024:
                raise ValidationError('El contenido descomprimido del Excel es demasiado grande.')
            if any(item.filename.lower().endswith('vbaproject.bin') for item in entries):
                raise ValidationError('Seleccione un libro .xlsx sin macros.')
            root = ElementTree.fromstring(archive.read('xl/workbook.xml'))
            names = [item.get('name', '') for item in root.findall('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}sheets/{http://schemas.openxmlformats.org/spreadsheetml/2006/main}sheet')]
            if not names or any(not name or len(name) > 31 for name in names) or len({name.casefold() for name in names}) != len(names):
                raise ValidationError('El Excel debe tener nombres de hoja únicos, de hasta 31 caracteres.')
            content_types = archive.read('[Content_Types].xml')
            if b'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml' not in content_types:
                raise ValidationError('El archivo debe ser un libro Excel .xlsx.')
            if fast:
                return names
        upload.seek(0)
        from .workbook_service import load_document
        workbook = load_document(upload.read(), read_only=True, data_only=True)
        try:
            sheets = workbook.sheetnames
            if not sheets:
                raise ValidationError('El Excel debe contener al menos una hoja.')
        finally:
            workbook.close()
        return sheets
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError('El archivo no es un libro Excel .xlsx válido.') from exc
    finally:
        upload.seek(0)


@require_POST
@api_permissions()
def motor_excel(request, motor_id):
    from .pdf_views import error_response
    from .plan_workbook import marker_assignment, WorkbookConflict, workspace_data
    motor = get_object_or_404(Motor.objects.select_related('plan'), pk=motor_id)
    try:
        preview = marker_assignment(request, motor)
        if preview is not None:
            return JsonResponse(preview)
        return JsonResponse({'motor': motor_data(motor), **workspace_data(motor.plan, request.user)})
    except ValidationError as exc:
        return error_response(exc, status=409 if isinstance(exc, WorkbookConflict) else 400)


@require_GET
@api_permissions()
def motor_excel_download(request, motor_id):
    motor = get_object_or_404(Motor, pk=motor_id)
    if motor.workbook_id:
        return FileResponse(
            BytesIO(bytes(motor.workbook.content)), as_attachment=True, filename=motor.workbook.name,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
    if not motor.excel:
        return JsonResponse({'error': 'Este motor aún no tiene un Excel asignado.'}, status=404)
    return FileResponse(
        motor.excel.open('rb'), as_attachment=True, filename=motor.excel_name,
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )


@require_GET
@api_permissions()
@never_cache
def motor_excel_preview(request, motor_id):
    from .pdf_views import error_response, unavailable_workbook
    from .plan_workbook import resolve_button_workbook
    from .workbook_service import load_document
    motor = get_object_or_404(Motor.objects.select_related('plan', 'plan__workbook', 'workbook', 'source_workbook'), pk=motor_id)
    doc, resolved_sheet, _ = resolve_button_workbook(motor)
    if not motor.excel and doc is None and not motor.workbook_id:
        return JsonResponse({'error': 'Este motor aún no tiene un Excel asignado.'}, status=404)
    try:
        if doc is not None:
            raw = bytes(doc.content)
        elif motor.workbook_id:
            raw = bytes(motor.workbook.content)
        else:
            with motor.excel.open('rb') as source:
                raw = source.read()
        workbook = load_document(raw, read_only=True, data_only=True)
    except OSError:
        return unavailable_workbook()
    except ValidationError as exc:
        return error_response(exc)
    try:
        sheet_name = request.GET.get('sheet') or resolved_sheet or motor.sheet_name or workbook.sheetnames[0]
        if sheet_name not in workbook.sheetnames:
            return JsonResponse({'error': 'La hoja solicitada no existe.'}, status=400)
        sheet = workbook[sheet_name]
        rows = list(sheet.iter_rows(
            max_row=min(sheet.max_row or 101, 101),
            max_col=min(sheet.max_column or 20, 20), values_only=True,
        ))
        return JsonResponse({
            'sheet': sheet_name, 'sheets': workbook.sheetnames, 'rows': rows[:100],
            'truncated': len(rows) > 100 or (sheet.max_column or 0) > 20,
        })
    finally:
        workbook.close()


@require_GET
@api_permissions()
def motor_workbook_metadata(request, motor_id):
    from .pdf_views import error_response, unavailable_workbook, workbook_data
    from .plan_workbook import ensure_workbook, assign_marker, initialize_marker, resolve_button_workbook
    from django.core.files.uploadedfile import SimpleUploadedFile
    motor = get_object_or_404(Motor.objects.select_related('plan'), pk=motor_id)
    try:
        ensure_workbook(motor.plan, request.user)
        motor.refresh_from_db()
        doc, resolved_sheet, _ = resolve_button_workbook(motor)
        if not resolved_sheet and not motor.sheet_name:
            if motor.excel:
                with motor.excel.open('rb') as source:
                    upload = SimpleUploadedFile(motor.excel_name or 'Motor.xlsx', source.read())
                assign_marker(motor, request.user, upload=upload)
            else:
                initialize_marker(motor, request.user)
            motor.refresh_from_db()
            doc, resolved_sheet, _ = resolve_button_workbook(motor)
        target_doc = doc or motor.workbook
        target_sheet = resolved_sheet or motor.sheet_name
        if not target_doc or not target_sheet:
            return JsonResponse({'error': 'Seleccione una hoja para este motor.'}, status=404)
        return JsonResponse(workbook_data(target_doc, user=request.user, sheet_name=target_sheet))
    except OSError:
        return unavailable_workbook()
    except ValidationError as exc:
        return error_response(exc)


@require_POST
@api_permissions('mobileApp.change_plan')
def update_plan(request, plan_id):
    from .pdf_views import json_body, error_response
    plan = get_object_or_404(Plan, pk=plan_id)
    try:
        name = json_body(request).get('name')
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 255:
            raise ValidationError('Ingrese un nombre de hasta 255 caracteres.')
    except ValidationError as exc:
        return error_response(exc)
    plan.name = name.strip()
    plan.save(update_fields=['name'])
    return JsonResponse(plan_data(plan, detail=True))


@require_POST
@api_permissions('mobileApp.delete_plan')
def delete_plan(request, plan_id):
    from .authorization import can_delete_plan
    from .project_views import permanently_delete_plan_records
    plan = get_object_or_404(Plan, pk=plan_id)
    if not can_delete_plan(request.user, plan):
        return JsonResponse({'error': 'Solo el administrador principal o los usuarios autorizados pueden eliminar planos.'}, status=403)
    with transaction.atomic():
        permanently_delete_plan_records([plan])
    return JsonResponse({'deleted': True})


@require_POST
@api_permissions()
def delete_cad_marker(request, motor_id):
    if not capabilities(request.user)['can_delete_cad_marker']:
        return JsonResponse({'error': 'No tiene permiso para eliminar botones de este plano.'}, status=403)
    from .maintenance_reports import archive_deleted_button
    with transaction.atomic():
        motor = get_object_or_404(Motor.objects.select_for_update(), pk=motor_id)
        legacy_file = (motor.excel.storage, motor.excel.name) if motor.excel else None
        archive_deleted_button(motor)
        motor.delete()
        if legacy_file:
            storage, name = legacy_file
            transaction.on_commit(lambda: storage.delete(name))
    # Motor originals and workbooks remain available independently of the pin.
    return JsonResponse({'deleted': True})


def cad_world_position(plan, sx, sy, *, sector_id=None, current=None):
    from .sectors import validate_button_sector

    if any(type(value) not in (float, int) or not math.isfinite(value) for value in (sx, sy)):
        raise ValidationError('Seleccione coordenadas dentro del plano.')
    root = ElementTree.fromstring(plan.svg)
    vx, vy, vw, vh = map(float, root.attrib['viewBox'].split())
    if not (vx <= sx <= vx + vw and vy <= sy <= vy + vh):
        raise ValidationError('El botón debe estar dentro del plano.')
    sector_id = validate_button_sector(plan, sector_id, 1, (sx, sy), view_box=(vx, vy, vw, vh))
    if current is not None and (sx, sy) == (current.svg_x, current.svg_y):
        return current.x, current.y, sector_id
    transform = root.get('data-wcs-transform')
    if not transform and plan.source:
        # Recover the transform from an older saved DXF. Re-rendering does
        # not replace the saved drawing or its Excel associations.
        with plan.source.open('rb') as source:
            from django.core.files.uploadedfile import SimpleUploadedFile
            upload = SimpleUploadedFile('saved.dxf', source.read())
        from .dxf_service import import_dxf
        recovered_svg, _ = import_dxf(upload)
        recovered = ElementTree.fromstring(recovered_svg)
        transform = recovered.get('data-wcs-transform')
        if recovered.get('viewBox') != root.get('viewBox'):
            transform = None
        if transform:
            a, b, c, d, e, f = map(float, transform.split())
            tolerance = max(vw, vh) * 1e-5
            for existing in plan.motors.all():
                if abs(a * existing.x + c * existing.y + e - existing.svg_x) > tolerance or abs(b * existing.x + d * existing.y + f - existing.svg_y) > tolerance:
                    transform = None
                    break
    if transform:
        a, b, c, d, e, f = map(float, transform.split())
        determinant = a * d - b * c
        x = (d * (sx - e) - c * (sy - f)) / determinant
        y = (-b * (sx - e) + a * (sy - f)) / determinant
    else:
        raise ValidationError('El plano archivado no contiene coordenadas CAD compatibles.')
    return x, y, sector_id


@require_POST
@api_permissions(allow_add=True)
def create_cad_marker(request, plan_id):
    from .pdf_views import error_response
    from .dxf_service import MAX_MOTORS
    from .plan_drafts import lock_plan_for_button_creation
    from .plan_workbook import initialize_button, new_button_options, WorkbookConflict
    from .maintenance import new_schedule
    from .sectors import SectorPermissionDenied, check_sector_permission
    try:
        with transaction.atomic():
            plan = lock_plan_for_button_creation(Plan.objects.all(), plan_id)
            data, category, origin, upload = new_button_options(request, plan)
            sx, sy = data.get('svg_x'), data.get('svg_y')
            raw_name = data.get('name', '')
            if not isinstance(raw_name, str) or (raw_name != '' and not raw_name.strip()) or len(raw_name.strip()) > 255:
                raise ValidationError('Ingrese un nombre de hasta 255 caracteres.')
            check_sector_permission(request.user, plan, data.get('sector_id'))
            x, y, sector_id = cad_world_position(plan, sx, sy, sector_id=data.get('sector_id'))
            if plan.motors.count() >= MAX_MOTORS:
                raise ValidationError('El plano supera el límite de 5.000 botones.')
            motor = Motor.objects.create(
                plan=plan, entity_key=f'manual/{uuid4().hex}', name=raw_name.strip(), category=category,
                show_description=data.get('show_description', False),
                button_color=data['button_color'], descriptions=data.get('descriptions'), sector_id=sector_id,
                x=x, y=y, z=0, svg_x=sx, svg_y=sy, svg_bounds=[sx, sy, 0, 0],
                **new_schedule(data, request.user, category),
            )
            initialize_button(motor, request.user, origin, upload)
            if motor.maintenance_key and not plan.draft_of_id:
                from .maintenance_reports import refresh_button_inboxes
                refresh_button_inboxes(motor)
    except SectorPermissionDenied as exc:
        return error_response(exc, status=403)
    except (ValidationError, ValueError, KeyError, ZeroDivisionError, OSError, ElementTree.ParseError) as exc:
        return error_response(exc, status=409 if isinstance(exc, WorkbookConflict) else 400)
    return JsonResponse({'motor': motor_data(motor)}, status=201)


@require_POST
@api_permissions('mobileApp.change_plan')
@transaction.atomic
def move_cad_marker(request, motor_id):
    from .pdf_views import json_body, error_response
    motor = get_object_or_404(Motor, pk=motor_id)
    try:
        data = json_body(request)
        plan = Plan.objects.select_for_update().get(pk=motor.plan_id)
        motor.refresh_from_db(from_queryset=Motor.objects.select_for_update())
        if 'sector_id' in data:
            sector_id = data['sector_id'] if data['sector_id'] is not None else ''
            sx, sy = data.get('svg_x', motor.svg_x), data.get('svg_y', motor.svg_y)
        else:
            sector_id = motor.sector_id
            sx, sy = data.get('svg_x'), data.get('svg_y')
        x, y, sector_id = cad_world_position(plan, sx, sy, sector_id=sector_id, current=motor)
        dx, dy = sx - motor.svg_x, sy - motor.svg_y
        bounds = motor.svg_bounds or [motor.svg_x, motor.svg_y, 0, 0]
        motor.svg_bounds = [bounds[0] + dx, bounds[1] + dy, bounds[2], bounds[3]]
        motor.x, motor.y, motor.svg_x, motor.svg_y = x, y, sx, sy
        motor.sector_id = sector_id
        motor.save(update_fields=['x', 'y', 'svg_x', 'svg_y', 'svg_bounds', 'sector_id'])
    except (ValidationError, ValueError, KeyError, ZeroDivisionError, OSError, ElementTree.ParseError) as exc:
        return error_response(exc)
    return JsonResponse({'motor': motor_data(motor)})
