import base64, hashlib, json, re, threading, time
from pathlib import Path
from uuid import UUID, uuid4
from django.db.models import Q
from django.http import JsonResponse, FileResponse
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.csrf import csrf_exempt
from django.urls import reverse
from django.core.exceptions import ValidationError
from mobileApp.authorization import api_permissions
from .cloud import CloudError

_CLOUD_PROJECTS_TTL = 60.0
_open_project_locks_guard = threading.Lock()
_open_project_locks = {}


def _open_project_lock(key):
    with _open_project_locks_guard:
        lock = _open_project_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _open_project_locks[key] = lock
        return lock


def _cloud_cache_path():
    from . import engine
    if not engine.active_directory:
        return None
    return engine.active_directory / 'cloud-projects.json'


def _cloud_cache_principal_key():
    from . import engine
    user = (engine.principal or {}).get('user') or {}
    return [user.get('company_id'), user.get('principal_id')]


def invalidate_cloud_cache():
    path = _cloud_cache_path()
    if path:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _deduplicate_cloud_projects(projects):
    ordered = sorted(projects, key=lambda item: str(item.get('date') or ''), reverse=True)
    seen_ids = set()
    seen_keys = set()
    unique = []
    for item in ordered:
        item_id = item.get('id')
        key = item.get('projectKey') or item_id
        if (item_id and item_id in seen_ids) or (key and key in seen_keys):
            continue
        if item_id:
            seen_ids.add(item_id)
        if key:
            seen_keys.add(key)
        unique.append(item)
    return unique

def error(exc):
    message=' '.join(exc.messages) if isinstance(exc,ValidationError) else str(exc)
    return JsonResponse({'error':message},status=getattr(exc,'status',400))

def session_data(request):
    from . import engine
    from mobileApp.views import session_data as original
    data=original(request)
    if data['user'] and engine.principal:
        identity=engine.principal['user']
        data['user']['id']=str(identity['company_id'])+':'+str(identity['principal_id'])
        data['user']['company_id']=identity['company_id']
    return data

@require_GET
def auth_session(request):
    from . import cloud, engine

    if not request.user.is_authenticated and engine.principal:
        try:
            refreshed = cloud.request('/auth/session', timeout=5)
            engine.renew_session({**engine.principal, **refreshed})
            request.user = engine.current_user()
        except CloudError:
            pass
    if request.user.is_authenticated and engine.active_directory and not (engine.active_directory / 'directory.json').is_file():
        from .hooks import refresh_directory
        refresh_directory()
    return JsonResponse(session_data(request))

@require_POST
def auth_login(request):
    from . import cloud,engine
    from .hooks import directory_expiry, refresh_directory
    try:
        data=json.loads(request.body)
        session=cloud.request('/auth/login',{'identifier':data.get('rut') or data.get('username',''),'password':data.get('password','')})
        engine.secret_store(session)
        engine.activate(session)
        directory_expiry.pop(engine.active_directory, None)
        from django.middleware.csrf import rotate_token
        rotate_token(request)
        request.user=engine.current_user()
        refresh_directory()
        return JsonResponse(session_data(request))
    except (ValueError,CloudError) as exc:
        return error(exc)

@require_POST
def auth_logout(request):
    from . import engine,cloud
    from .models import PendingOperation
    if PendingOperation.objects.publishable().exclude(kind='inbox_dismiss').filter(state__in=['pending','uploading','conflict']).exists():
        return JsonResponse({'error':'Hay cambios pendientes. Sincroniza antes de cerrar sesión.'},status=409)
    try:
        if engine.principal:
            cloud.request('/auth/logout',{})
    except CloudError:
        pass
    engine.secret_store(clear=True)
    engine.activate(None)
    from django.middleware.csrf import rotate_token
    rotate_token(request)
    from django.contrib.auth.models import AnonymousUser
    request.user=AnonymousUser()
    return JsonResponse(session_data(request))

def registration_companies(request):
    from .cloud import request as remote
    try:
        return JsonResponse(remote('/registration/companies'))
    except CloudError as exc:
        return error(exc)

@require_POST
def registration(request):
    from .cloud import request as remote
    try:
        return JsonResponse(remote('/registration/request',json.loads(request.body)),status=201)
    except (CloudError,ValueError) as exc:
        return error(exc)

def index(request):
    from mobileApp.views import index as original
    from .hooks import html_response
    return html_response(original(request))

def management(request):
    from django.shortcuts import render
    from mobileApp.authorization import is_administrator
    from mobileApp.company_brand import brand_context
    from mobileApp.tenant_runtime import offline_user_id
    from mobileApp.pwa import asset_version
    from .hooks import html_response
    if not is_administrator(request.user):
        return JsonResponse({'error':'Solo los administradores pueden gestionar esta información.'},status=403)
    return html_response(render(request,'mobileApp/management.html',{'interface_user_id':offline_user_id(request),
        'asset_version':asset_version(),'can_create_users':request.user.app_profile.is_primary_administrator,
        'can_edit_company':request.user.app_profile.is_primary_administrator,**brand_context()}))

def company_logo(request,size=None):
    from .engine import principal
    from django.http import HttpResponse,Http404
    from mobileApp.models import CompanyBrand
    if not principal:
        raise Http404
    data=CompanyBrand.objects.filter(company_id=principal['user']['company_id']).values_list('logo_png',flat=True).first()
    if not data:
        raise Http404
    return HttpResponse(bytes(data),content_type='image/png')

def administration(request, action=''):
    from .cloud import request as remote
    try:
        data=json.loads(request.body) if request.method=='POST' else None
        result = remote('/administration/'+action,data,method=request.method)
        if action.rstrip('/') == 'users' and request.method == 'POST':
            from . import engine
            from .hooks import directory_expiry

            directory_expiry.pop(engine.active_directory, None)
            if result.get('sign_in_again'):
                engine.secret_store(clear=True)
                engine.activate(None)
            elif 'own_profile' in result:
                engine.renew_session({**engine.principal, 'user': {**engine.principal['user'], **result.pop('own_profile')}})
        if action.rstrip('/') == 'categories' and request.method == 'POST':
            from mobileApp.models import ButtonCategory
            if result.get('deleted'):
                ButtonCategory.objects.filter(pk=data['id']).delete()
            else:
                from .hooks import cache_category
                category = cache_category(result)
                if not data.get('id'):
                    result = {**result, 'id': str(category.pk)}
        return JsonResponse(result)
    except (CloudError,ValueError) as exc:
        return error(exc)


def change_password(request):
    from django.shortcuts import render, redirect
    from mobileApp.company_brand import brand_context
    from mobileApp.pwa import asset_version
    from . import cloud, engine
    from .hooks import html_response

    if not request.user.is_authenticated:
        return redirect('index')
    if request.method == 'GET':
        return html_response(render(request, 'mobileApp/change_password.html', {
            'asset_version': asset_version(), **brand_context(),
        }))
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    password = request.POST.get('new_password', '')
    if password != request.POST.get('confirm_password'):
        return JsonResponse({'error': 'Las contraseñas nuevas no coinciden.'}, status=400)
    try:
        cloud.request('/auth/password', {'current_password': request.POST.get('current_password', ''), 'new_password': password}, timeout=12)
    except CloudError as exc:
        return error(exc)
    engine.secret_store(clear=True)
    engine.activate(None)
    return JsonResponse({'url': '/', 'changed': True})

def unpublished_plans(model, user):
    from mobileApp.models import PdfPlan

    plans = model.objects.filter(imported_by=user, draft_of__isnull=True, saved_project__isnull=True)
    return plans.filter(cloud_origin='') if model is PdfPlan else plans


@require_GET
def state(request):
    from mobileApp.authorization import can_access_plan
    from mobileApp.models import PdfPlan, Plan
    from .models import PendingOperation

    rows, drafts = [], []
    if request.user.is_authenticated:
        rows = list(PendingOperation.objects.publishable().exclude(kind='inbox_dismiss').exclude(state='done').values(
            'id', 'entity', 'kind', 'state', 'error', 'attempts', 'payload'))
        for row in rows:
            payload = row.pop('payload')
            if row['kind'] == 'project':
                kind, plan_id = payload['kind'], payload['plan_id']
                row.update(name=payload['name'], plan_kind=kind,
                           detail_url=reverse('detail_pdf' if kind == 'pdf' else 'plan_detail', args=[plan_id]),
                           export_url=reverse('download_saved_project', args=[payload['saved_id']]))
        for kind, model in (('pdf', PdfPlan), ('dxf', Plan)):
            for plan in unpublished_plans(model, request.user):
                drafts.append({
                    'kind': kind, 'name': plan.name, 'date': plan.imported_at.isoformat(),
                    'detail_url': reverse('detail_pdf' if kind == 'pdf' else 'plan_detail', args=[plan.pk]),
                    'export_url': (reverse('download_project', args=[kind, plan.pk])
                                   if can_access_plan(request.user, plan, 'can_export') else None),
                    'discard_url': reverse('discard_native_draft', args=[kind, plan.pk]),
                })
    drafts.sort(key=lambda row: row['date'], reverse=True)
    return JsonResponse({'count': len(rows), 'rows': rows, 'drafts': drafts,
                         'syncing': any(row['state'] == 'uploading' for row in rows), 'unavailable': False})


@require_POST
def discard_draft(request, kind, plan_id):
    from django.http import Http404
    from django.shortcuts import get_object_or_404
    from mobileApp.project_service import plan_model
    from mobileApp.project_views import clear_plan_files

    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Inicia sesión para descartar el borrador.'}, status=401)
    if kind not in ('pdf', 'dxf'):
        raise Http404
    plan = get_object_or_404(unpublished_plans(plan_model(kind), request.user), pk=plan_id)
    clear_plan_files(kind, plan)
    return JsonResponse({'deleted': True, 'plan_id': plan_id})


@api_permissions(allow_add=True)
def edit_grants(request, kind, plan_id):
    from mobileApp.authorization import (
        can_manage_all_plan_permissions, can_manage_plan_permissions, manageable_sectors_for_user,
    )
    from mobileApp.plan_permission_views import requested_grants
    from mobileApp.project_views import get_plan
    from .cloud import request as remote
    from .models import RemoteReference

    if request.method not in ('GET', 'POST'):
        return JsonResponse({'error': 'Método no permitido.'}, status=405)
    request_plan = get_plan(kind, plan_id)
    plan = request_plan.draft_of if request_plan.draft_of_id else request_plan
    if not can_manage_plan_permissions(request.user, request_plan):
        return JsonResponse({'error': 'Solo el dueño del plano, el administrador principal o el creador de un sector puede gestionar estos permisos.'}, status=403)
    if not RemoteReference.objects.filter(pk=plan.cloud_key).exists():
        return JsonResponse({'error': 'Publica el plano antes de compartir permisos.'}, status=409)
    full_manager = can_manage_all_plan_permissions(request.user, plan)
    allowed_levels = None if full_manager else {'sector'}
    try:
        url = '/projects/' + plan.cloud_key + '/permissions'
        reply = remote(url, timeout=12)
        if request.method == 'POST':
            if not reply.get('supports_levels'):
                return JsonResponse({'error': 'El servicio compartido aún no admite permisos por nivel.'}, status=503)
            data = json.loads(request.body)
            if not isinstance(data, dict):
                raise ValidationError('Seleccione una lista válida de usuarios.')
            sectors = {row['id']: row for row in manageable_sectors_for_user(request.user, request_plan)}
            for row in (reply.get('sectors') or []):
                if isinstance(row, dict) and row.get('id'):
                    if full_manager or row.get('created_by') == request.user.get_username():
                        sectors.setdefault(row['id'], row)
            grants = requested_grants(data, sectors, allowed_levels=allowed_levels)
            if any(level == 'sector' for level, _ in grants.values()) and not reply.get('supports_sectors'):
                return JsonResponse({'error': 'El servicio compartido aún no admite permisos por sector.'}, status=503)
            reply = remote(url, data, method='POST', timeout=12)
        reply.setdefault('supports_sectors', False)
        reply.setdefault('permission_scope', 'full' if full_manager else 'sector_creator')
        reply.setdefault('allowed_levels', ['add', 'sector', 'full'] if full_manager else ['sector'])
        return JsonResponse(reply)
    except (CloudError, ValidationError, ValueError) as exc:
        return error(exc)


def cache_project_grant(item, user, plan):
    from mobileApp.models import PlanEditGrant
    from mobileApp.plan_drafts import PERMISSION_CHANGED

    grants = PlanEditGrant.objects.filter(user=user, cloud_key=plan.cloud_key)
    previous = grants.values_list('level', 'sector_id').first()
    level = item.get('edit_level')
    if 'edit_level' not in item and item.get('can_edit'):
        level = PlanEditGrant.Level.ADD
    sector_id = (item.get('edit_sector_id') or '') if level == PlanEditGrant.Level.SECTOR else ''
    if previous == (level, sector_id) or (previous is None and level is None):
        return
    if level == PlanEditGrant.Level.SECTOR or (previous and level != PlanEditGrant.Level.FULL):
        plan.drafts.filter(draft_user=user).update(draft_version=PERMISSION_CHANGED)
    if level in PlanEditGrant.Level.values:
        grants.update_or_create(user=user, cloud_key=plan.cloud_key, defaults={'level': level, 'sector_id': sector_id})
    else:
        grants.delete()


def copies(request):
    from mobileApp.models import PdfPlan,Plan
    from mobileApp.project_views import local_copy_data
    from .engine import current_user
    from .models import RemoteReference
    user=current_user()
    rows=[]
    if user:
        remote_keys = RemoteReference.objects.values_list('pk', flat=True)
        for kind,model in [('pdf',PdfPlan),('dxf',Plan)]:
            qs = model.objects.filter(draft_of__isnull=True)
            if kind == 'pdf':
                qs = qs.filter(Q(saved_project__isnull=False) | ~Q(cloud_origin='') | Q(cloud_key__in=remote_keys))
            else:
                qs = qs.filter(saved_project__isnull=False)
            for plan in qs:
                row=local_copy_data(kind,plan,user)
                row.update(kind=kind,plan_id=plan.pk,id=plan.pk,downloaded_at=plan.imported_at.isoformat(),size=plan.size)
                row['clear_url']=f'/api/native/copies/{kind}/{plan.pk}/clear/'
                rows.append(row)
    return JsonResponse({'plans':rows})

@require_POST
def clear_copy(request,kind,plan_id):
    from .models import PendingOperation
    from mobileApp.project_views import get_plan
    plan=get_plan(kind,plan_id)
    if PendingOperation.objects.filter(entity=plan.cloud_key).exclude(state='done').exists():
        return JsonResponse({'error':'Esta copia tiene cambios pendientes. Sincronízala antes de retirarla.'},status=409)
    plan._keep_cloud=True
    plan.delete()
    return JsonResponse({'deleted':True,'local_only':True})

@require_POST
def export_upload(request):
    from . import engine
    identifier=json.loads(request.body).get('file','')
    if not re.fullmatch('[0-9a-f]{32}',identifier):
        return JsonResponse({'error':'Archivo no válido.'},status=400)
    source=engine.upload_root()/identifier
    destination=engine.response_root()/identifier
    import shutil
    shutil.copyfile(source,destination)
    return JsonResponse({'url':'/__local_file/'+identifier})

def cloud_projects(request):
    from .cloud import request as remote
    from mobileApp.cloud_projects import project_title

    force = request.GET.get('refresh') == '1'
    cache_path = _cloud_cache_path()
    principal_key = _cloud_cache_principal_key()
    projects = None
    if not force and cache_path and cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding='utf-8'))
            if (cached.get('principal') == principal_key
                    and isinstance(cached.get('projects'), list)
                    and time.time() - float(cached.get('at', 0)) < _CLOUD_PROJECTS_TTL):
                projects = cached['projects']
        except (OSError, ValueError, TypeError):
            projects = None
    try:
        if projects is None:
            result = remote('/projects')
            projects = _deduplicate_cloud_projects(result['projects'])
            if cache_path:
                try:
                    cache_path.write_text(json.dumps({
                        'at': time.time(),
                        'principal': principal_key,
                        'projects': projects,
                    }), encoding='utf-8')
                except OSError:
                    pass
        return JsonResponse({'plans':[{
            **item,'title':project_title(item['name']),'cloud_key':item.get('projectKey'),
            'open_url':reverse('open_cloud_project',args=[item['id']]),
            'delete_url':reverse('delete_cloud_project',args=[item['id']])} for item in projects]})
    except CloudError as exc:
        return error(exc)

def sync_project_repair_state(item, plan=None):
    from datetime import date
    from django.db import transaction
    from mobileApp.maintenance import next_date
    from mobileApp.maintenance_defects import restore_defects
    from mobileApp.models import DefectRepair, LatestMaintenance, ResolvedDefect
    from .models import PendingOperation

    with transaction.atomic():
        for row in item.get('latest_maintenances') or []:
            LatestMaintenance.objects.update_or_create(
                maintenance_key=row['maintenance_key'],
                defaults={
                    'title': row['title'],
                    'description': row.get('description', ''),
                    'performed_on': date.fromisoformat(row['performed_on']),
                },
            )
        resolved_ids = item.get('resolved_defects') or []
        if resolved_ids:
            ResolvedDefect.objects.bulk_create([ResolvedDefect(pk=pk) for pk in resolved_ids], ignore_conflicts=True)
        has_pending = PendingOperation.objects.filter(entity=item['projectKey']).exclude(state='done').exists()
        if 'active_repairs' in item and not has_pending:
            active_repairs = item['active_repairs'] or []
            active_ids = {str(row['id']) for row in active_repairs}
            DefectRepair.objects.filter(plan_key=item['projectKey']).exclude(
                status=DefectRepair.Status.DONE,
            ).exclude(pk__in=active_ids).delete()
            for row in active_repairs:
                DefectRepair.objects.update_or_create(
                    pk=row['id'],
                    defaults={
                        'maintenance_key': row['maintenance_key'],
                        'plan_key': row['plan_key'],
                        'plan_name': row['plan_name'],
                        'button_name': row['button_name'],
                        'piece': row['piece'],
                        'defect': row['defect'],
                        'assigner_name': row.get('assigner_name', ''),
                        'assignee_name': row.get('assignee_name', ''),
                        'status': row['status'],
                        'attempt': row.get('attempt', 0),
                        'performed_on': date.fromisoformat(row['performed_on']) if row.get('performed_on') else None,
                        'title': row.get('title', ''),
                        'description': row.get('description', ''),
                        'maintenance_title': row.get('maintenance_title', ''),
                        'maintenance_description': row.get('maintenance_description', ''),
                        'maintenance_result': row.get('maintenance_result', ''),
                        'repair_feedback': row.get('repair_feedback', ''),
                        'maintenance_feedback': row.get('maintenance_feedback', ''),
                    },
                )
        owner_username = (item.get('owner_username') or '').strip()
        owner_name = (item.get('owner_name') or '').strip()
        if owner_username and owner_username != 'remote-owner-unknown' and owner_name and owner_name != owner_username:
            from django.contrib.auth import get_user_model
            member, created = get_user_model().objects.get_or_create(username=owner_username)
            if created:
                member.set_unusable_password()
            if not member.get_full_name():
                parts = owner_name.split(None, 1)
                member.first_name = parts[0]
                member.last_name = parts[1] if len(parts) > 1 else ''
                member.save()
            elif created:
                member.save()
        if plan is not None and not has_pending:
            owner_username = item.get('owner_username') or ''
            if owner_username and plan.owner_username in ('', 'remote-owner-unknown') and owner_username != plan.owner_username:
                plan.owner_username = owner_username
                plan.save(update_fields=['owner_username'])
            latest_map = {
                row.maintenance_key: row.performed_on
                for row in LatestMaintenance.objects.all()
            }
            for marker in plan.markers.all():
                changed_fields = []
                if marker.maintenance_defects:
                    updated_defects = restore_defects(
                        marker.maintenance_defects, restore=True, maintenance_key=marker.maintenance_key,
                    )
                    if updated_defects != marker.maintenance_defects:
                        marker.maintenance_defects = updated_defects
                        changed_fields.append('maintenance_defects')
                approved = latest_map.get(marker.maintenance_key) if marker.maintenance_key else None
                if approved and marker.last_maintenance and marker.maintenance_interval and approved > marker.last_maintenance:
                    marker.last_maintenance = approved
                    marker.next_maintenance = next_date(approved, marker.maintenance_interval, marker.maintenance_unit)
                    changed_fields.extend(['last_maintenance', 'next_maintenance'])
                if changed_fields:
                    marker.save(update_fields=changed_fields)


@require_POST
def open_project(request,pdf_id):
    from tempfile import TemporaryDirectory
    from zipfile import BadZipFile, ZipFile
    from .cloud import request as remote
    from .engine import current_user
    from .models import RemoteReference
    from mobileApp.project_service import import_downloaded_project, import_project
    from mobileApp.models import PdfPlan,Plan
    from mobileApp.pdf_views import pdf_data
    from mobileApp.views import plan_data
    try:
        item=remote('/projects/'+pdf_id)
        user=current_user()
        if user is None:
            return JsonResponse({'error':'Inicia sesión para abrir el proyecto.'},status=401)
        from mobileApp.authorization import capabilities
        def result(kind,plan,warning=''):
            cache_project_grant(item, user, plan)
            data=pdf_data(plan) if kind=='pdf' else plan_data(plan,detail=True)
            if item.get('owner_name') and (not data.get('owner_name') or data.get('owner_name') == item.get('owner_username')):
                data['owner_name'] = item['owner_name']
            data['permissions']=capabilities(user,plan)
            full_edit = data['permissions']['can_change_plan']
            for button in data.get('markers', data.get('motors', [])):
                button.pop('_plan_button', None)
                button['can_edit'] = full_edit
            return JsonResponse({'plan':data,'warning':warning})
        model=PdfPlan if item['kind']=='pdf' else Plan
        with _open_project_lock(item['projectKey']):
            previous=model.objects.filter(cloud_key=item['projectKey'],draft_of__isnull=True).first()
            reference=RemoteReference.objects.filter(pk=item['projectKey']).first()
            if previous and reference and reference.revision==item['revision']:
                sync_project_repair_state(item, previous)
                return result(item['kind'],previous)
            from .models import PendingOperation
            if previous and (model.objects.filter(draft_of=previous,draft_dirty=True).exists()
                             or PendingOperation.objects.filter(entity=previous.cloud_key).exclude(state='done').exists()):
                return result(item['kind'],previous,'Hay una nueva versión en la nube. Se conserva tu copia con cambios locales para evitar sobrescribirlos.')
            with TemporaryDirectory() as temporary:
                archive=None
                manifest=None
                source_bytes=None
                book_bytes=None
                if item.get('archive'):
                    archive=Path(temporary)/'project.planproj'
                    remote('/files/'+item['archive'],output=archive)
                    try:
                        with ZipFile(archive) as package:
                            if package.getinfo('manifest.json').file_size>8*1024*1024:
                                raise ValidationError('El índice del proyecto es demasiado grande.')
                            manifest=json.loads(package.read('manifest.json'))
                    except (BadZipFile, KeyError, UnicodeError, ValueError) as exc:
                        raise ValidationError('El proyecto descargado está dañado o incompleto.') from exc
                else:
                    from .sync import download_project_files
                    manifest, source_bytes, book_bytes = download_project_files(item, temporary)
                if (not isinstance(manifest,dict) or manifest.get('format')!='motor-plan-project'
                        or not isinstance(manifest.get('markers'),list) or len(manifest['markers'])>5000
                        or any(not isinstance(marker,dict) for marker in manifest['markers'])):
                    raise ValidationError('El archivo no contiene una configuración de proyecto válida.')
                from django.core.files import File
                from django.db import transaction
                from mobileApp.models import ButtonCategory
                with transaction.atomic():
                    # Referenced category tags are a device-local cache of this
                    # authorized company's published project, never a cloud write.
                    for marker in manifest.get('markers',[]):
                        identifier,name=marker.get('category_id'),marker.get('category_name')
                        if identifier and name:
                            try:
                                identifier=UUID(identifier)
                            except (ValueError,TypeError,AttributeError) as exc:
                                raise ValidationError('La categoría de un botón no es válida.') from exc
                            if not isinstance(name,str) or not 1<=len(name)<=80:
                                raise ValidationError('El nombre de la categoría no es válido.')
                            if not ButtonCategory.objects.filter(pk=identifier).exists() and not ButtonCategory.objects.filter(name__iexact=name).exists():
                                ButtonCategory.objects.create(pk=identifier,name=name)
                    sync_project_repair_state(item)
                    if archive is not None:
                        with archive.open('rb') as stream:
                            kind,plan=import_project(File(stream,name='proyecto.planproj'),user,restore_maintenance=True)
                    else:
                        kind,plan=import_downloaded_project(manifest,source_bytes,book_bytes,user,restore_maintenance=True)
                    if kind!=item['kind']:
                        raise ValidationError('El archivo recibido no corresponde al formato del proyecto.')
                    if previous:
                        model.objects.filter(pk=previous.pk).update(cloud_key='replaced_'+uuid4().hex)
                    plan.cloud_key=item['projectKey']
                    if hasattr(plan,'cloud_origin'):
                        plan.cloud_origin=item['id']
                    plan.owner_username=item.get('owner_username') or manifest.get('owner_username') or 'remote-owner-unknown'
                    plan.save()
                    RemoteReference.objects.update_or_create(pk=plan.cloud_key,defaults={'revision':item['revision'],'metadata':item})
                    if previous:
                        from mobileApp.project_views import clear_plan_files
                        clear_plan_files(kind,previous)
                    if kind=='pdf':
                        from mobileApp.project_views import clear_plan_files
                        known_remote_keys = set(RemoteReference.objects.exclude(pk=item['projectKey']).values_list('pk', flat=True))
                        orphans = PdfPlan.objects.filter(cloud_origin=item['id'], draft_of__isnull=True).exclude(pk=plan.pk).exclude(cloud_key=item['projectKey'])
                        for orphan in orphans:
                            if orphan.cloud_key in known_remote_keys:
                                continue
                            if PdfPlan.objects.filter(draft_of=orphan, draft_dirty=True).exists():
                                continue
                            if PendingOperation.objects.filter(entity=orphan.cloud_key).exclude(state='done').exists():
                                continue
                            clear_plan_files('pdf', orphan)
            return result(kind,plan)
    except BadZipFile:
        return error(ValidationError('El Excel descargado con el plano está dañado o incompleto.'))
    except (CloudError,ValueError,ValidationError) as exc:
        return error(exc)

@require_POST
def delete_project(request,pdf_id):
    from .cloud import request as remote
    try:
        return JsonResponse(remove_cloud_project(pdf_id))
    except CloudError as exc:
        return error(exc)

def remove_cloud_project(cloud_id):
    from .cloud import request as remote
    from .models import RemoteReference,PendingOperation
    from mobileApp.models import PdfPlan
    from mobileApp.project_views import clear_plan_files
    from django.db.models import Q
    local=list(PdfPlan.objects.filter(cloud_origin=cloud_id,draft_of__isnull=True))
    reference=RemoteReference.objects.filter(project_key__in=[p.cloud_key for p in local]).first()
    if reference and reference.metadata.get('delete_operation'):
        item=reference.metadata
        operation_id=item['delete_operation']
    else:
        item=remote('/projects/'+cloud_id)
        if PendingOperation.objects.filter(entity=item['projectKey']).exclude(state='done').exists():
            raise CloudError('Este plano tiene cambios pendientes. Espera a que termine la subida antes de eliminarlo.',409)
        operation_id=str(uuid4())
        RemoteReference.objects.update_or_create(pk=item['projectKey'],defaults={
            'revision':item['revision'],'metadata':{**item,'delete_operation':operation_id}})
    receipt=remote('/projects/'+cloud_id,{'operation_id':operation_id,'base_revision':item['revision']},method='DELETE')
    if not receipt.get('deleted'):
        raise CloudError('El servidor no confirmó la eliminación. La copia local se conserva.')
    removed=[]
    for plan in PdfPlan.objects.filter(Q(cloud_origin=cloud_id)|Q(cloud_key=receipt['projectKey']),draft_of__isnull=True):
        removed.append(plan.pk);clear_plan_files('pdf',plan)
    RemoteReference.objects.filter(pk=receipt['projectKey']).delete()
    invalidate_cloud_cache()
    return {**receipt,'local_ids':removed}

@require_POST
@api_permissions()
def delete_local_plan(request,plan_id,kind='pdf'):
    from mobileApp.project_views import get_plan,clear_plan_files
    from mobileApp.authorization import can_delete_plan
    from .models import RemoteReference,PendingOperation
    plan=get_plan(kind,plan_id)
    if not can_delete_plan(request.user,plan):
        return JsonResponse({'error':'Solo el creador o un administrador puede eliminar este plano.'},status=403)
    if plan.draft_of_id:
        plan=plan.draft_of
    reference=RemoteReference.objects.filter(pk=plan.cloud_key).first()
    try:
        if kind=='pdf' and (plan.cloud_origin or reference):
            cloud_id=plan.cloud_origin or reference.metadata.get('id') or reference.metadata.get('source')
            return JsonResponse(remove_cloud_project(cloud_id))
        operations=PendingOperation.objects.filter(entity=plan.cloud_key).exclude(state='done')
        if operations.filter(attempts__gt=0).exists():
            raise CloudError('Hay una subida pendiente de confirmar. Espera a que termine antes de eliminar el plano.',409)
        operations.filter(attempts=0,state='pending').update(state='done',error='Guardado cancelado por eliminación local.')
        if operations.exists():
            raise CloudError('La transferencia ya está en curso. Espera su confirmación antes de eliminar el plano.',409)
        plan.refresh_from_db()
        reference=RemoteReference.objects.filter(pk=plan.cloud_key).first()
        if kind=='pdf' and (plan.cloud_origin or reference):
            return JsonResponse(remove_cloud_project(plan.cloud_origin or reference.metadata.get('id')))
        # Preserve independent workbook-library entries, as the PWA does.
        if kind=='pdf':
            from mobileApp.pdf_views import delete_pdf_plan
            return delete_pdf_plan(request,plan_id=plan.pk)
        from mobileApp.views import delete_plan
        return delete_plan(request,plan_id=plan.pk)
    except CloudError as exc:
        return error(exc)

@require_GET
@api_permissions()
def project_version(request,kind,plan_id):
    from mobileApp.project_views import get_plan
    from mobileApp.models import SavedProject
    from .models import PendingOperation,RemoteReference
    from .cloud import request as remote
    plan=get_plan(kind,plan_id)
    if plan.draft_of_id:plan=plan.draft_of
    saved=SavedProject.objects.filter(**{'pdf_plan_id' if kind=='pdf' else 'cad_plan_id':plan.pk}).first()
    current=saved.saved_at.isoformat() if saved else ''
    result={'stale':bool(request.GET.get('version') and current and request.GET['version']!=current),
            'remote':False,'latest_version':current,'refresh_url':reverse('refresh_project',args=[kind,plan.pk]),'verified':True}
    has_pending=PendingOperation.objects.filter(entity=plan.cloud_key).exclude(state__in=['done','conflict']).exists()
    if kind=='pdf' and plan.cloud_origin:
        try:
            item=remote('/projects/'+plan.cloud_origin+'?meta=version',timeout=6)
            cache_project_grant(item, request.user, plan)
            if not has_pending:
                previous=RemoteReference.objects.filter(pk=plan.cloud_key).first()
                result['remote']=bool(previous and previous.revision not in (item['revision'],item.get('legacy_revision')))
                result['stale']=result['stale'] or result['remote']
        except CloudError as exc:
            result.update(verified=False,warning=str(exc))
    return JsonResponse(result)

@require_POST
@api_permissions()
def refresh_project(request,kind,plan_id):
    from mobileApp.project_views import get_plan
    from .models import PendingOperation,RemoteReference
    from .cloud import request as remote
    plan=get_plan(kind,plan_id)
    if plan.draft_of_id:plan=plan.draft_of
    if kind=='pdf' and plan.cloud_origin:
        if PendingOperation.objects.filter(entity=plan.cloud_key).exclude(state='done').exists():
            plan_already_current=True
        else:
            previous=RemoteReference.objects.filter(pk=plan.cloud_key).first()
            if previous:
                try:
                    item=remote('/projects/'+plan.cloud_origin+'?meta=version',timeout=6)
                    cache_project_grant(item, request.user, plan)
                    plan_already_current=previous.revision in (item['revision'],item.get('legacy_revision'))
                except CloudError as exc:
                    return error(exc)
            else:
                plan_already_current=False
        if not plan_already_current:
            return open_project(request,plan.cloud_origin)
    from mobileApp.pdf_views import pdf_data
    from mobileApp.views import plan_data
    from mobileApp.authorization import capabilities
    data=pdf_data(plan) if kind=='pdf' else plan_data(plan,detail=True);data['permissions']=capabilities(request.user,plan)
    return JsonResponse({'plan':data,'warning':''})
