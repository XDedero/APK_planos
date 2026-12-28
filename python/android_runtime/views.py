import base64, hashlib, json, logging, re, threading, time
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4
from django.db import connections, transaction
from django.db.models import F, Q
from django.http import HttpResponse, JsonResponse, FileResponse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.csrf import csrf_exempt
from django.urls import reverse
from django.core.exceptions import ValidationError
from mobileApp.authorization import api_permissions
from .cloud import CloudError

_CLOUD_PROJECTS_TTL = 10.0
_CLOUD_PROJECTS_MODAL_TTL = 2.0
_LIVE_POLL_INTERVAL = 1.2
_open_project_locks_guard = threading.Lock()
_open_project_locks = {}
_live_poll_lock = threading.Lock()
_live_poll_inflight = set()
_live_poll_last = {}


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
        can_del = bool(data['user'].get('can_delete_plans') or identity.get('can_delete_plans') or identity.get('primary_administrator'))
        data['user']['can_delete_plans']=can_del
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
    from . import engine, cloud, publication
    from .models import PendingOperation

    pending_ops = PendingOperation.objects.publishable().exclude(kind='inbox_dismiss').filter(
        state__in=['pending', 'uploading'],
    )
    if pending_ops.exists() and engine.principal:
        deadline = time.monotonic() + 8.0
        while pending_ops.exists() and time.monotonic() < deadline:
            try:
                result = publication.synchronize()
            except Exception:
                break
            if not result.get('syncing'):
                break
            time.sleep(0.25)
    try:
        if engine.principal:
            cloud.request('/auth/logout', {})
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
    from .models import PendingOperation

    rows = []
    if request.user.is_authenticated:
        rows = list(PendingOperation.objects.publishable().exclude(kind='inbox_dismiss').exclude(state='done').values(
            'id', 'entity', 'kind', 'state', 'error', 'attempts', 'payload'))
        for row in rows:
            payload = row.pop('payload')
            if row['kind'] == 'project':
                kind, plan_id = payload['kind'], payload['plan_id']
                row.update(name=payload['name'], plan_kind=kind,
                           detail_url=reverse('detail_pdf' if kind == 'pdf' else 'plan_detail', args=[plan_id]),
                           export_url=reverse('download_saved_project', args=[payload['saved_id']]),
                           discard_url=(f"/api/native/operations/{row['id']}/discard/" if row['state'] == 'conflict' else None))
    return JsonResponse({'count': len(rows), 'rows': rows, 'drafts': [],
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


@require_POST
def discard_operation(request, operation_id):
    from .models import PendingOperation, RemoteReference
    from mobileApp.models import PdfPlan, SavedProject

    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Inicia sesión para descartar el cambio en conflicto.'}, status=401)
    operation = PendingOperation.objects.filter(pk=operation_id, state='conflict').first()
    if operation is None:
        return JsonResponse({'error': 'El conflicto ya no existe o ya fue resuelto.'}, status=404)
    entity = operation.entity
    payload = operation.payload or {}
    plan_id = payload.get('plan_id')
    with transaction.atomic():
        PendingOperation.objects.filter(entity=entity, state='conflict').delete()
        PendingOperation.objects.filter(entity=entity, kind='project', state='pending', attempts=0).delete()
        remaining = PendingOperation.objects.filter(entity=entity).exclude(state='done').exists()
        if not remaining:
            SavedProject.objects.filter(pdf_plan__cloud_key=entity).update(
                cloud_status='synced', cloud_stage='done', cloud_progress=100, cloud_error='',
            )
            reference = RemoteReference.objects.filter(pk=entity).first()
            if reference:
                meta = {**(reference.metadata or {}), 'live_revision': '', 'content_revision': '', 'metadata_revision': ''}
                RemoteReference.objects.filter(pk=entity).update(revision='', metadata=meta)
    return JsonResponse({'discarded': True, 'entity': entity, 'plan_id': plan_id})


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
                row['has_pending_changes'] = bool(_has_unsynced_project_changes(plan, include_saved_status=True))
                row['clear_url']=f'/api/native/copies/{kind}/{plan.pk}/clear/'
                rows.append(row)
    return JsonResponse({'plans':rows})

@require_POST
def clear_copy(request,kind,plan_id):
    from mobileApp.project_views import clear_plan_files, get_plan
    from mobileApp.project_service import plan_model
    with transaction.atomic():
        initial = get_plan(kind, plan_id)
        plan = plan_model(kind).objects.select_for_update().get(pk=initial.pk)
        if _has_unsynced_project_changes(plan.draft_of or plan, include_saved_status=True):
            return JsonResponse({'error':'Esta copia tiene cambios pendientes. Sincronízala antes de retirarla.'},status=409)
        clear_plan_files(kind, plan)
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

def _purge_tombstoned_local_plans(deleted):
    from mobileApp.models import PdfPlan
    from mobileApp.project_views import clear_plan_files
    from . import engine, pdf_cache
    from .models import PendingOperation, RemoteReference

    if not deleted:
        return []
    deleted_keys = {str(row.get('cloud_key') or '').strip() for row in deleted if isinstance(row, dict)}
    deleted_origins = {str(row.get('cloud_origin') or '').strip() for row in deleted if isinstance(row, dict)}
    deleted_keys.discard('')
    deleted_origins.discard('')
    if not deleted_keys and not deleted_origins:
        return []

    query = Q(pk__in=[])
    if deleted_keys:
        query |= Q(cloud_key__in=deleted_keys)
    if deleted_origins:
        query |= Q(cloud_origin__in=deleted_origins)

    company_id = ((engine.principal or {}).get('user') or {}).get('company_id')
    purged_ids = []
    evict_origins = set(deleted_origins)
    protected_keys = set()
    protected_origins = set()
    plan_ids = list(PdfPlan.objects.filter(query, draft_of__isnull=True).values_list('pk', flat=True))
    for plan_id in plan_ids:
        with transaction.atomic():
            locked = PdfPlan.objects.select_for_update().filter(pk=plan_id, draft_of__isnull=True).first()
            if locked is None:
                continue
            if _has_unsynced_project_changes(locked, include_saved_status=True):
                if locked.cloud_key:
                    protected_keys.add(locked.cloud_key)
                if locked.cloud_origin:
                    protected_origins.add(locked.cloud_origin)
                continue
            if locked.cloud_origin:
                evict_origins.add(locked.cloud_origin)
            purged_ids.append(locked.pk)
            clear_plan_files('pdf', locked)

    if deleted_keys:
        for key in deleted_keys:
            if key in protected_keys:
                continue
            if not PendingOperation.objects.filter(entity=key).exclude(state='done').exists():
                RemoteReference.objects.filter(pk=key).delete()
    if company_id:
        for origin in evict_origins - protected_origins:
            pdf_cache.evict_cached_pdf(company_id, origin)
    return purged_ids


def _sync_local_delete_permission(request, value):
    from . import engine
    from mobileApp.models import UserProfile
    if type(value) is not bool or not request.user.is_authenticated:
        return
    profile = getattr(request.user, 'app_profile', None)
    if profile is not None and profile.can_delete_plans != value:
        UserProfile.objects.filter(pk=profile.pk).update(can_delete_plans=value)
        profile.can_delete_plans = value
    if engine.principal and isinstance(engine.principal.get('user'), dict):
        if engine.principal['user'].get('can_delete_plans') != value:
            updated = {**engine.principal, 'user': {**engine.principal['user'], 'can_delete_plans': value}}
            engine.principal = updated
            try:
                engine.secret_store(updated)
            except Exception:
                pass


def cloud_projects(request):
    from .cloud import request as remote
    from mobileApp.authorization import user_can_delete_plans
    from mobileApp.cloud_projects import project_title

    force = request.GET.get('refresh') == '1'
    modal = request.GET.get('modal') == '1'
    ttl = _CLOUD_PROJECTS_MODAL_TTL if modal else _CLOUD_PROJECTS_TTL
    cache_path = _cloud_cache_path()
    principal_key = _cloud_cache_principal_key()
    projects = None
    deleted = []
    catalog_revision = ''
    remote_can_delete = None
    purged_local_ids = []
    if not force and cache_path and cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding='utf-8'))
            if (cached.get('principal') == principal_key
                    and isinstance(cached.get('projects'), list)
                    and time.time() - float(cached.get('at', 0)) < ttl):
                projects = cached['projects']
                deleted = cached.get('deleted') or []
                catalog_revision = cached.get('catalog_revision') or ''
                if type(cached.get('can_delete_plans')) is bool:
                    remote_can_delete = cached['can_delete_plans']
        except (OSError, ValueError, TypeError):
            projects = None
    try:
        if projects is None:
            fetch_started_at = timezone.now()
            result = remote('/projects?verify=1' if force else '/projects')
            projects = _deduplicate_cloud_projects(result.get('projects') or [])
            deleted = result.get('deleted') if isinstance(result.get('deleted'), list) else []
            catalog_revision = str(result.get('catalog_revision') or '')
            if type(result.get('can_delete_plans')) is bool:
                remote_can_delete = result['can_delete_plans']
                _sync_local_delete_permission(request, remote_can_delete)
            if deleted:
                purged_local_ids = _purge_tombstoned_local_plans(deleted)
            if isinstance(result.get('projects'), list) and len(projects) < 300:
                from mobileApp.models import PdfPlan, SavedProject
                active_ids = {str(item.get('id') or '').strip() for item in projects if item.get('id')}
                active_keys = {str(item.get('projectKey') or '').strip() for item in projects if item.get('projectKey')}
                recent_cutoff = fetch_started_at - timedelta(seconds=15) if not force else None
                recent_saved_ids = (
                    set(SavedProject.objects.filter(saved_at__gte=recent_cutoff, pdf_plan_id__isnull=False).values_list('pdf_plan_id', flat=True))
                    if recent_cutoff is not None else set()
                )
                missing_tombstones = []
                for local_plan in PdfPlan.objects.filter(draft_of__isnull=True).exclude(cloud_origin=''):
                    if local_plan.cloud_origin in active_ids or local_plan.cloud_key in active_keys:
                        continue
                    if recent_cutoff is not None and (
                        (local_plan.imported_at and local_plan.imported_at >= recent_cutoff)
                        or local_plan.pk in recent_saved_ids
                    ):
                        continue
                    missing_tombstones.append({
                        'cloud_key': local_plan.cloud_key or '',
                        'cloud_origin': local_plan.cloud_origin or '',
                    })
                if missing_tombstones:
                    purged_local_ids = sorted(set(purged_local_ids) | set(_purge_tombstoned_local_plans(missing_tombstones)))
            if cache_path:
                try:
                    cache_payload = {
                        'at': time.time(),
                        'principal': principal_key,
                        'projects': projects,
                        'deleted': deleted,
                        'catalog_revision': catalog_revision,
                    }
                    if remote_can_delete is not None:
                        cache_payload['can_delete_plans'] = remote_can_delete
                    cache_path.write_text(json.dumps(cache_payload), encoding='utf-8')
                except OSError:
                    pass
        elif remote_can_delete is not None:
            _sync_local_delete_permission(request, remote_can_delete)
        can_delete = remote_can_delete if remote_can_delete is not None else user_can_delete_plans(request.user)
        return JsonResponse({
            'plans': [{
                **item, 'title': project_title(item['name']), 'cloud_key': item.get('projectKey'),
                'open_url': reverse('open_cloud_project', args=[item['id']]),
                'delete_url': reverse('delete_cloud_project', args=[item['id']]),
                'can_delete': bool(item['can_delete']) if type(item.get('can_delete')) is bool else bool(can_delete),
            } for item in projects],
            'deleted': deleted,
            'can_delete_plans': bool(can_delete),
            'catalog_revision': catalog_revision,
            'purged_local_ids': purged_local_ids,
        })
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
                    'used_parts': row.get('used_parts') or [],
                },
            )
        resolved_ids = item.get('resolved_defects') or []
        if resolved_ids:
            ResolvedDefect.objects.bulk_create([ResolvedDefect(pk=pk) for pk in resolved_ids], ignore_conflicts=True)
        has_pending = (_has_unsynced_project_changes(plan) if plan is not None
                       else PendingOperation.objects.filter(entity=item['projectKey']).exclude(state='done').exists())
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
            if not plan.auto_save:
                plan.auto_save = True
                plan.save(update_fields=['auto_save'])
            plan.drafts.filter(draft_dirty=False).delete()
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


def _has_unsynced_project_changes(plan, *, include_saved_status=False):
    from mobileApp.live_plans import target
    from mobileApp.models import LivePlanState, PdfPlan, SavedProject
    from .models import PendingOperation

    unsynced = (
        plan.drafts.filter(draft_dirty=True).exists()
        or LivePlanState.objects.filter(**target(plan), revision__gt=F('archived_revision')).exists()
        or (bool(plan.cloud_key) and PendingOperation.objects.filter(entity=plan.cloud_key).exclude(state='done').exists())
    )
    if unsynced or not include_saved_status:
        return unsynced
    saved_filter = {
        'pdf_plan' if isinstance(plan, PdfPlan) else 'cad_plan': plan,
        'cloud_status__in': ('pending', 'uploaded', 'partial', 'error'),
    }
    return SavedProject.objects.filter(**saved_filter).exists()


def _same_remote_state(reference, item, *, allow_legacy=False):
    if not reference:
        return False
    accepted = (item['revision'], item.get('legacy_revision')) if allow_legacy else (item['revision'],)
    if reference.revision not in accepted:
        return False
    remote_meta = item.get('metadata_revision') or ''
    if remote_meta:
        local_meta = (reference.metadata or {}).get('metadata_revision') or ''
        if local_meta != remote_meta:
            return False
    return True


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
            if not plan.draft_of_id and not plan.auto_save:
                plan.auto_save = True
                type(plan).objects.filter(pk=plan.pk, auto_save=False).update(auto_save=True)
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
        pending_warning = 'Hay una nueva versión en la nube. Se conserva tu copia con cambios locales para evitar sobrescribirlos.'
        with _open_project_lock(item['projectKey']):
            previous=model.objects.filter(cloud_key=item['projectKey'],draft_of__isnull=True).first()
            reference=RemoteReference.objects.filter(pk=item['projectKey']).first()
            if previous and _same_remote_state(reference, item):
                sync_project_repair_state(item, previous)
                return result(item['kind'],previous)
            if previous and _has_unsynced_project_changes(previous):
                return result(item['kind'], previous, pending_warning)
            with TemporaryDirectory() as temporary:
                archive=None
                manifest=None
                source_bytes=None
                book_bytes=None
                update_meta={}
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
                    from .sync import fetch_project_update
                    update_meta = fetch_project_update(item, temporary, previous=previous, reference=reference)
                    manifest = update_meta['manifest']
                    source_bytes = update_meta['source_bytes']
                    book_bytes = update_meta['book_bytes']
                if (not isinstance(manifest,dict) or manifest.get('format')!='motor-plan-project'
                        or not isinstance(manifest.get('markers'),list) or len(manifest['markers'])>5000
                        or any(not isinstance(marker,dict) for marker in manifest['markers'])):
                    raise ValidationError('El archivo no contiene una configuración de proyecto válida.')
                from django.core.files import File
                from django.db import transaction
                from django.utils import timezone
                from mobileApp.models import ButtonCategory, SavedProject
                from .sync import reference_metadata_for
                with transaction.atomic():
                    locked_prev=model.objects.select_for_update().filter(cloud_key=item['projectKey'],draft_of__isnull=True).first()
                    if locked_prev is not None:
                        previous = locked_prev
                    if previous and _has_unsynced_project_changes(previous):
                        return result(item['kind'], previous, pending_warning)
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
                    if previous and archive is None and item['kind'] == 'pdf':
                        kind = 'pdf'
                        plan = _apply_remote_live_snapshot(
                            previous, item, manifest, source_bytes, book_bytes, user,
                            edge_sheet_hashes=update_meta.get('edge_sheet_hashes'),
                            source_md5=update_meta.get('source_md5', ''),
                            source_size=update_meta.get('source_size', 0),
                            workbook_md5=update_meta.get('workbook_md5', ''),
                        )
                        saved_row = SavedProject.objects.filter(pdf_plan=plan).first()
                        if saved_row is not None:
                            saved_row.name = plan.name
                            saved_row.content = ''
                            saved_row.saved_at = timezone.now()
                            saved_row.cloud_status = 'synced'
                            saved_row.cloud_error = ''
                            saved_row.cloud_stage = 'done'
                            saved_row.cloud_progress = 100
                            saved_row._skip_cloud_queue = True
                            saved_row.save()
                    else:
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
                        if hasattr(plan,'cloud_workbook_version') and item.get('workbook'):
                            plan.cloud_workbook_version=f"{item['workbook']}:{item['revision']}"
                        plan.auto_save = True
                        plan.owner_username=item.get('owner_username') or manifest.get('owner_username') or 'remote-owner-unknown'
                        plan.save()
                        ref_meta = reference_metadata_for(
                            item,
                            previous_meta=(reference.metadata if reference else None),
                            plan=plan,
                            manifest=manifest,
                            source_md5=update_meta.get('source_md5', ''),
                            source_size=update_meta.get('source_size', 0),
                            workbook_md5=update_meta.get('workbook_md5', ''),
                            edge_sheet_hashes=update_meta.get('edge_sheet_hashes'),
                        )
                        RemoteReference.objects.update_or_create(pk=plan.cloud_key,defaults={'revision':item['revision'],'metadata':ref_meta})
                        if plan.auto_save:
                            from mobileApp import live_plans
                            from mobileApp.models import LivePlanState
                            live_state, _ = LivePlanState.objects.get_or_create(**live_plans.target(plan))
                            LivePlanState.objects.filter(pk=live_state.pk).update(
                                revision=F('revision') + 1, archived_revision=F('revision') + 1, editor=user,
                            )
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
                            if _has_unsynced_project_changes(orphan):
                                continue
                            clear_plan_files('pdf', orphan)
            return result(kind,plan)
    except BadZipFile:
        return error(ValidationError('El Excel descargado con el plano está dañado o incompleto.'))
    except CloudError as exc:
        if getattr(exc, 'status', 0) == 404:
            _purge_tombstoned_local_plans([{'cloud_key': pdf_id, 'cloud_origin': pdf_id}])
            invalidate_cloud_cache()
        return error(exc)
    except (ValueError,ValidationError) as exc:
        return error(exc)

@require_POST
def delete_project(request,pdf_id):
    from mobileApp.authorization import user_can_delete_plans
    if not user_can_delete_plans(request.user):
        return JsonResponse({'error':'Solo el administrador principal o los usuarios autorizados pueden eliminar planos.'},status=403)
    try:
        return JsonResponse(remove_cloud_project(pdf_id))
    except CloudError as exc:
        return error(exc)

def remove_cloud_project(cloud_id):
    from .cloud import request as remote
    from .models import RemoteReference,PendingOperation
    from mobileApp.models import PdfPlan
    from mobileApp.project_views import permanently_delete_plan_records
    from django.db.models import Q
    local=list(PdfPlan.objects.filter(cloud_origin=cloud_id,draft_of__isnull=True))
    reference=RemoteReference.objects.filter(project_key__in=[p.cloud_key for p in local]).first()
    if reference and reference.metadata.get('delete_operation'):
        item=reference.metadata
        operation_id=item['delete_operation']
    else:
        try:
            item=remote('/projects/'+cloud_id)
        except CloudError as exc:
            if getattr(exc, 'status', 0) != 404:
                raise
            with transaction.atomic():
                copies = list(PdfPlan.objects.filter(Q(cloud_origin=cloud_id)|Q(cloud_key=cloud_id),draft_of__isnull=True))
                keys = [p.cloud_key for p in copies if p.cloud_key]
                if keys:
                    PendingOperation.objects.filter(entity__in=keys).exclude(state='uploading').update(
                        state='done', error='Eliminado: el proyecto ya no existe en la nube.',
                    )
                    RemoteReference.objects.filter(pk__in=keys).delete()
                ref_name = ((reference.metadata or {}).get('name') or '').strip() if reference else ''
                removed = permanently_delete_plan_records(
                    copies,
                    keep_cloud=True,
                    extra_cloud_keys=tuple(keys),
                    extra_cloud_origins=(cloud_id,),
                    extra_plan_names=(ref_name,) if ref_name else (),
                )
            from . import engine, pdf_cache
            company_id = ((engine.principal or {}).get('user') or {}).get('company_id')
            if company_id:
                pdf_cache.evict_cached_pdf(company_id, cloud_id)
            invalidate_cloud_cache()
            return {'deleted':True,'projectKey':keys[0] if keys else '','cloud_key':keys[0] if keys else '','cloud_origin':cloud_id,'local_ids':removed}
        if PendingOperation.objects.filter(entity=item['projectKey']).exclude(state__in=['done','conflict']).exists():
            raise CloudError('Este plano tiene cambios pendientes. Espera a que termine la subida antes de eliminarlo.',409)
        PendingOperation.objects.filter(entity=item['projectKey'], state='conflict').update(
            state='done', error='Guardado en conflicto cancelado por eliminación.',
        )
        operation_id=str(uuid4())
        RemoteReference.objects.update_or_create(pk=item['projectKey'],defaults={
            'revision':item['revision'],'metadata':{**item,'delete_operation':operation_id}})
    receipt=remote('/projects/'+cloud_id,{'operation_id':operation_id,'base_revision':item['revision']},method='DELETE')
    if not receipt.get('deleted'):
        raise CloudError('El servidor no confirmó la eliminación. La copia local se conserva.')
    with transaction.atomic():
        copies = list(PdfPlan.objects.filter(Q(cloud_origin=cloud_id)|Q(cloud_key=receipt['projectKey']),draft_of__isnull=True))
        item_name = item.get('name', '').strip() if isinstance(item.get('name'), str) else ''
        removed = permanently_delete_plan_records(
            copies,
            keep_cloud=True,
            extra_cloud_keys=(receipt['projectKey'],) if receipt.get('projectKey') else (),
            extra_cloud_origins=(cloud_id,),
            extra_plan_names=(item_name,) if item_name else (),
        )
    from . import engine, pdf_cache
    company_id = ((engine.principal or {}).get('user') or {}).get('company_id')
    if company_id:
        pdf_cache.evict_cached_pdf(company_id, cloud_id)
    RemoteReference.objects.filter(pk=receipt['projectKey']).delete()
    invalidate_cloud_cache()
    return {**receipt,'cloud_key':receipt.get('projectKey',''),'cloud_origin':cloud_id,'local_ids':removed}

@require_POST
@api_permissions()
def delete_local_plan(request,plan_id,kind='pdf'):
    from mobileApp.project_views import get_plan
    from mobileApp.authorization import can_delete_plan
    from .models import RemoteReference,PendingOperation
    plan=get_plan(kind,plan_id)
    if not can_delete_plan(request.user,plan):
        return JsonResponse({'error':'Solo el administrador principal o los usuarios autorizados pueden eliminar planos.'},status=403)
    if plan.draft_of_id:
        plan=plan.draft_of
    reference=RemoteReference.objects.filter(pk=plan.cloud_key).first()
    try:
        if kind=='pdf' and (plan.cloud_origin or reference):
            cloud_id=plan.cloud_origin or reference.metadata.get('id') or reference.metadata.get('source')
            return JsonResponse(remove_cloud_project(cloud_id))
        operations=PendingOperation.objects.filter(entity=plan.cloud_key).exclude(state='done')
        if operations.filter(state='uploading').exists():
            raise CloudError('La transferencia ya está en curso. Espera su confirmación antes de eliminar el plano.',409)
        if operations.filter(state='pending', attempts__gt=0).exists():
            raise CloudError('Hay una subida pendiente de confirmar. Espera a que termine antes de eliminar el plano.',409)
        operations.filter(state='conflict').update(state='done',error='Guardado en conflicto cancelado por eliminación local.')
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
    from mobileApp import live_plans
    from mobileApp.project_views import get_plan
    from mobileApp.models import SavedProject
    from .models import PendingOperation,RemoteReference
    from .cloud import request as remote
    plan=get_plan(kind,plan_id)
    if plan.draft_of_id:plan=plan.draft_of
    if not plan.auto_save:
        with transaction.atomic():
            plan.auto_save = True
            plan.save(update_fields=['auto_save'])
            plan.drafts.filter(draft_dirty=False).delete()
    saved=SavedProject.objects.filter(**{'pdf_plan_id' if kind=='pdf' else 'cad_plan_id':plan.pk}).first()
    current=saved.saved_at.isoformat() if saved else ''
    conflict_op = PendingOperation.objects.filter(
        entity=plan.cloud_key, kind='project', state='conflict',
    ).order_by('-created_at').first()
    has_pending = PendingOperation.objects.filter(entity=plan.cloud_key).exclude(state__in=['done', 'conflict']).exists()
    result = {
        'stale': bool(request.GET.get('version') and current and request.GET['version'] != current),
        'remote': False, 'latest_version': current, 'auto_save': True,
        'live_revision': live_plans.revision_token(request.user, plan),
        'refresh_url': reverse('refresh_project', args=[kind, plan.pk]), 'verified': True,
        'has_conflict': bool(conflict_op),
        'conflict_error': conflict_op.error if conflict_op else '',
        'conflict_operation_id': str(conflict_op.pk) if conflict_op else None,
        'conflict_discard_url': (f'/api/native/operations/{conflict_op.pk}/discard/' if conflict_op else None),
    }
    if conflict_op:
        result['stale'] = False
        result['remote'] = False
    elif kind == 'pdf' and plan.cloud_origin:
        try:
            item = remote('/projects/' + plan.cloud_origin + '?meta=version', timeout=6)
            cache_project_grant(item, request.user, plan)
            if not has_pending:
                previous = RemoteReference.objects.filter(pk=plan.cloud_key).first()
                result['remote'] = bool(previous and not _same_remote_state(previous, item, allow_legacy=True))
                result['stale'] = result['remote'] if request.GET.get('live') == '1' else (result['stale'] or result['remote'])
        except CloudError as exc:
            result.update(verified=False, warning=str(exc))
    elif request.GET.get('live') == '1':
        result['stale'] = False
    return JsonResponse(result)

@require_POST
@api_permissions()
def refresh_project(request,kind,plan_id):
    from mobileApp.project_views import get_plan
    from .models import PendingOperation,RemoteReference
    from .cloud import request as remote
    plan=get_plan(kind,plan_id)
    if plan.draft_of_id:plan=plan.draft_of
    conflict_exists = False
    if kind=='pdf' and plan.cloud_origin:
        conflict_exists = PendingOperation.objects.filter(entity=plan.cloud_key, state='conflict').exists()
        if PendingOperation.objects.filter(entity=plan.cloud_key).exclude(state='done').exists():
            plan_already_current=True
        else:
            previous=RemoteReference.objects.filter(pk=plan.cloud_key).first()
            if previous:
                try:
                    item=remote('/projects/'+plan.cloud_origin+'?meta=version',timeout=6)
                    cache_project_grant(item, request.user, plan)
                    plan_already_current=_same_remote_state(previous, item, allow_legacy=True)
                except CloudError as exc:
                    return error(exc)
            else:
                plan_already_current=False
        if not plan_already_current:
            return open_project(request,plan.cloud_origin)
    if not plan.draft_of_id and not plan.auto_save:
        plan.auto_save = True
        type(plan).objects.filter(pk=plan.pk, auto_save=False).update(auto_save=True)
    from mobileApp.pdf_views import pdf_data
    from mobileApp.views import plan_data
    from mobileApp.authorization import capabilities
    data=pdf_data(plan) if kind=='pdf' else plan_data(plan,detail=True);data['permissions']=capabilities(request.user,plan)
    warning = 'Hay cambios locales en conflicto con la nube. Actualiza el plano desde la nube.' if conflict_exists else ''
    return JsonResponse({'plan':data,'warning':warning})


def _apply_remote_live_snapshot(plan, item, manifest, source_bytes, book_bytes, user, live_info=None,
                                *, edge_sheet_hashes=None, source_md5='', source_size=0, workbook_md5='',
                                allow_unsynced=False):
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.utils import timezone
    from mobileApp import live_plans
    from mobileApp.button_descriptions import imported_details
    from mobileApp.display_settings import clean_display
    from mobileApp.maintenance import import_schedule, keep_approved_date
    from mobileApp.models import (
        ButtonCategory, LatestMaintenance, LivePlanState, PdfMarker, PdfPlan, PlanWorkbookSheet, WorkbookDocument,
    )
    from mobileApp.project_service import MAX_PROJECT_BYTES, validate_pdf_source
    from mobileApp.sectors import button_sector, clean_sectors
    from mobileApp.views import validate_excel
    from .models import RemoteReference
    from .sync import reference_metadata_for

    if not isinstance(manifest, dict) or manifest.get('format') != 'motor-plan-project' or not isinstance(manifest.get('markers'), list):
        raise ValidationError('El archivo no es un proyecto compatible de esta aplicación.')
    key = manifest.get('workbook')
    specs = manifest.get('sheets')
    book_specs = manifest.get('workbooks') or []
    book_name = next((row.get('name') for row in book_specs if isinstance(row, dict) and row.get('key') == key), None) or (
        plan.workbook.name if plan.workbook_id else 'workbook.xlsx'
    )
    validated_sheets = None
    if book_bytes is not None:
        validated_sheets = validate_excel(SimpleUploadedFile(book_name, book_bytes), max_bytes=MAX_PROJECT_BYTES, fast=True)
        if not isinstance(specs, list) or not specs or len(specs) != len(validated_sheets):
            raise ValidationError('Las hojas del proyecto no coinciden con su Excel.')
        if any(not isinstance(row, dict) or row.get('name') not in validated_sheets for row in specs):
            raise ValidationError('Una hoja del proyecto no existe.')

    with transaction.atomic():
        plan = PdfPlan.objects.select_for_update().filter(pk=plan.pk).first()
        if plan is None or (not allow_unsynced and _has_unsynced_project_changes(plan)):
            return
        for marker_item in manifest.get('markers', []):
            identifier, name = marker_item.get('category_id'), marker_item.get('category_name')
            if identifier and name:
                try:
                    parsed = UUID(str(identifier))
                except (ValueError, TypeError, AttributeError):
                    continue
                if isinstance(name, str) and 1 <= len(name) <= 80:
                    if not ButtonCategory.objects.filter(pk=parsed).exists() and not ButtonCategory.objects.filter(name__iexact=name).exists():
                        ButtonCategory.objects.create(pk=parsed, name=name)

        document = plan.workbook or plan.listing
        if book_bytes is not None:
            mode = manifest.get('workbook_mode') or (document.plan_mode if document else 'imported')
            if document is not None:
                from mobileApp.file_content import write_content
                written_ref = write_content(book_bytes, 'xlsx') if book_bytes else b''
                WorkbookDocument.objects.filter(pk=document.pk).update(
                    name=book_name, content=written_ref, plan_mode=mode,
                    revision=F('revision') + 1, updated_by=user, updated_at=timezone.now(),
                )
                document.refresh_from_db()
            else:
                document = WorkbookDocument.objects.create(
                    name=book_name, content=book_bytes, plan_mode=mode, updated_by=user,
                )
            PlanWorkbookSheet.objects.filter(workbook=document).delete()
            PlanWorkbookSheet.objects.bulk_create([
                PlanWorkbookSheet(
                    workbook=document, name=row['name'], is_listing=bool(row.get('is_listing')),
                    is_primary=bool(row.get('is_primary')), listing_order=int(row.get('listing_order') or 0),
                    is_protected=bool(row.get('is_protected', row.get('is_primary'))),
                    origin_uuid=row.get('origin_uuid'), created_by=user,
                )
                for row in specs
            ])
        elif document is not None and isinstance(specs, list) and specs:
            existing_sheets = {row.name: row for row in document.plan_sheets.all()}
            spec_names = [row.get('name') for row in specs if isinstance(row, dict) and row.get('name')]
            if len(spec_names) == len(specs) and set(spec_names) == set(existing_sheets):
                for row in specs:
                    cur = existing_sheets[row['name']]
                    changed_sheet_fields = []
                    desired = {
                        'is_listing': bool(row.get('is_listing')),
                        'is_primary': bool(row.get('is_primary')),
                        'listing_order': int(row.get('listing_order') or 0),
                        'is_protected': bool(row.get('is_protected', row.get('is_primary'))),
                        'origin_uuid': UUID(str(row['origin_uuid'])) if row.get('origin_uuid') else None,
                    }
                    for fname, fval in desired.items():
                        if getattr(cur, fname) != fval:
                            setattr(cur, fname, fval)
                            changed_sheet_fields.append(fname)
                    if changed_sheet_fields:
                        cur.save(update_fields=changed_sheet_fields)

        if source_bytes:
            new_src_md5 = hashlib.md5(source_bytes).hexdigest()
            existing_src_md5 = ''
            if plan.source:
                try:
                    with plan.source.open('rb') as stream:
                        h = hashlib.md5()
                        while chunk := stream.read(256 * 1024):
                            h.update(chunk)
                        existing_src_md5 = h.hexdigest()
                except OSError:
                    existing_src_md5 = ''
            if not existing_src_md5 or new_src_md5 != existing_src_md5 or len(source_bytes) != plan.size:
                old_storage, old_name = (plan.source.storage, plan.source.name) if plan.source else (None, None)
                plan.pages = validate_pdf_source(source_bytes)
                plan.size = len(source_bytes)
                plan.source.save('plan.pdf', SimpleUploadedFile('plan.pdf', source_bytes), save=False)
                if old_storage and old_name and old_name != plan.source.name:
                    transaction.on_commit(lambda st=old_storage, nm=old_name: st.delete(nm))

        plan.name = (manifest.get('name') or plan.name)[:255]
        plan.sectors = clean_sectors(manifest.get('sectors', []), pages=len(plan.pages or []))
        plan.display_settings = clean_display(manifest.get('display_settings', {}))
        if item.get('id'):
            plan.cloud_origin = item['id']
        if item.get('workbook') and item.get('revision'):
            plan.cloud_workbook_version = f"{item['workbook']}:{item['revision']}"
        plan.auto_save = True
        owner_username = item.get('owner_username') or manifest.get('owner_username') or ''
        if owner_username:
            plan.owner_username = owner_username
        plan.workbook = document
        plan.listing = document if manifest.get('listing') or (document and document.plan_sheets.filter(is_listing=True).exists()) else None
        plan.save()

        categories = list(ButtonCategory.objects.values_list('id', 'name'))
        category_ids = {str(identifier): identifier for identifier, _ in categories}
        category_names = {name.casefold(): identifier for identifier, name in categories}

        marker_entries = []
        for marker_item in manifest.get('markers', []):
            sector_id = marker_item.get('sector_id')
            sector = button_sector(plan.sectors, sector_id, marker_item['page'])
            details = imported_details(marker_item)
            schedule = import_schedule(marker_item, user, restore=True)
            marker_entries.append((marker_item, {
                'sector_id': sector['id'] if sector else sector_id,
                **details,
                **schedule,
            }))

        latest = LatestMaintenance.objects.in_bulk({entry['maintenance_key'] for _, entry in marker_entries} - {None})
        for _, entry in marker_entries:
            approved = latest.get(entry['maintenance_key'])
            if approved:
                keep_approved_date(entry, approved.performed_on)

        unmatched = list(plan.markers.order_by('id'))
        def take_match(marker_item, sched):
            mkey = sched.get('maintenance_key')
            if mkey:
                for idx, row in enumerate(unmatched):
                    if row.maintenance_key == mkey:
                        return unmatched.pop(idx)
            target_tuple = (marker_item['page'], marker_item.get('sheet', '') or '', marker_item.get('label', '') or '')
            for idx, row in enumerate(unmatched):
                if (row.page, row.sheet_name or '', row.label or '') == target_tuple:
                    return unmatched.pop(idx)
            for idx, row in enumerate(unmatched):
                if row.page == marker_item['page'] and row.x == marker_item['x'] and row.y == marker_item['y']:
                    return unmatched.pop(idx)
            return None

        for marker_item, detail in marker_entries:
            fields = {
                'page': marker_item['page'],
                'x': marker_item['x'],
                'y': marker_item['y'],
                'label': marker_item.get('label', ''),
                'has_area': marker_item.get('has_area', False),
                'area_radius_x': marker_item.get('area_radius_x'),
                'area_radius_y': marker_item.get('area_radius_y'),
                'area_color': marker_item.get('area_color', 'rgba(59, 130, 246, 0.25)'),
                'workbook': document,
                'sheet_name': marker_item.get('sheet', ''),
                'category_id': category_ids.get(str(marker_item.get('category_id') or '')) or category_names.get((marker_item.get('category_name') or '').casefold()),
                **detail,
            }
            existing = take_match(marker_item, detail)
            if existing is not None:
                changed_fields = []
                for field_name, field_value in fields.items():
                    if getattr(existing, field_name) != field_value:
                        setattr(existing, field_name, field_value)
                        changed_fields.append(field_name)
                if existing.plan_id != plan.pk:
                    existing.plan = plan
                    changed_fields.append('plan')
                if changed_fields:
                    existing.save(update_fields=changed_fields)
            else:
                PdfMarker.objects.create(plan=plan, **fields)

        if unmatched:
            PdfMarker.objects.filter(pk__in=[row.pk for row in unmatched]).delete()

        if plan.auto_save:
            plan.drafts.filter(draft_dirty=False).delete()

        live_state, _ = LivePlanState.objects.get_or_create(**live_plans.target(plan))
        LivePlanState.objects.filter(pk=live_state.pk).update(
            revision=F('revision') + 1, archived_revision=F('revision') + 1, editor=user,
        )
        existing_ref = RemoteReference.objects.filter(pk=plan.cloud_key).first()
        metadata = reference_metadata_for(
            item,
            previous_meta=(existing_ref.metadata if existing_ref else None),
            plan=plan,
            manifest=manifest,
            source_md5=source_md5,
            source_size=source_size,
            workbook_md5=workbook_md5,
            edge_sheet_hashes=edge_sheet_hashes,
            live_info=live_info,
        )
        RemoteReference.objects.update_or_create(
            pk=plan.cloud_key,
            defaults={'revision': item.get('revision', ''), 'metadata': metadata},
        )
    return plan


def _poll_remote_live_once(directory, plan_id, cloud_id, cloud_key):
    from tempfile import TemporaryDirectory
    from zipfile import BadZipFile, ZipFile
    from mobileApp import live_plans
    from mobileApp.models import LivePlanState, PdfPlan
    from . import engine
    from .cloud import SessionClient
    from .models import RemoteReference

    queryset = PdfPlan.objects.filter(pk=plan_id, cloud_key=cloud_key, draft_of__isnull=True)
    with engine.account_scope(directory) as active:
        if not active or not engine.principal:
            return
        plan = queryset.first()
        if not plan or _has_unsynced_project_changes(plan):
            return
        reference = RemoteReference.objects.filter(pk=cloud_key).first()
        meta = (reference.metadata or {}) if reference else {}
        base_revision = reference.revision if reference else None
        remote = SessionClient(engine.principal).request
    info = remote('/projects/' + cloud_id + '/live', timeout=8)
    if meta.get('live_revision') == info.get('revision'):
        return
    if meta.get('content_revision') and meta.get('content_revision') == info.get('content_revision'):
        with engine.account_scope(directory) as active:
            if not active:
                return
            with _open_project_lock(cloud_key), transaction.atomic():
                locked = queryset.select_for_update().first()
                user = engine.current_user()
                if not locked or not user or _has_unsynced_project_changes(locked):
                    return
                reference = RemoteReference.objects.filter(pk=cloud_key, revision=base_revision).first()
                if not reference:
                    return
                cache_project_grant(info, user, locked)
                if not locked.auto_save:
                    locked.auto_save = True
                    locked.save(update_fields=['auto_save'])
                    locked.drafts.filter(draft_dirty=False).delete()
                    live_state, _ = LivePlanState.objects.get_or_create(**live_plans.target(locked))
                    LivePlanState.objects.filter(pk=live_state.pk).update(
                        revision=F('revision') + 1, archived_revision=F('revision') + 1, editor=user,
                    )
                reference.metadata = {**reference.metadata, 'auto_save': True, 'live_revision': info.get('revision', '')}
                reference.save(update_fields=['metadata'])
        return

    item = remote('/projects/' + cloud_id, timeout=12)
    with TemporaryDirectory() as temporary:
        manifest = None
        source_bytes = None
        book_bytes = None
        update_meta = {}
        if item.get('archive'):
            archive = Path(temporary) / 'project.planproj'
            remote('/files/' + item['archive'], output=archive, timeout=20)
            try:
                with ZipFile(archive) as package:
                    manifest = json.loads(package.read('manifest.json'))
                    source_bytes = package.read(manifest['source'])
                    book_key = manifest.get('workbook') or manifest.get('listing')
                    book = next((row for row in manifest.get('workbooks', []) if row.get('key') == book_key), None)
                    if book:
                        book_bytes = package.read(book['path'])
            except (BadZipFile, KeyError, UnicodeError, ValueError):
                return
        else:
            from .sync import fetch_project_update
            with engine.account_scope(directory) as active:
                if not active:
                    return
                fresh_plan = queryset.select_related('workbook').first()
                fresh_ref = RemoteReference.objects.filter(pk=cloud_key).first()
                if not fresh_plan or _has_unsynced_project_changes(fresh_plan):
                    return
                if fresh_ref and fresh_ref.revision != base_revision:
                    return
                update_meta = fetch_project_update(item, temporary, previous=fresh_plan, reference=fresh_ref, client=remote)
                manifest = update_meta['manifest']
                source_bytes = update_meta['source_bytes']
                book_bytes = update_meta['book_bytes']
        with engine.account_scope(directory) as active:
            if not active:
                return
            with _open_project_lock(cloud_key), transaction.atomic():
                fresh_plan = queryset.first()
                user = engine.current_user()
                if not fresh_plan or not user or _has_unsynced_project_changes(fresh_plan):
                    return
                current_revision = RemoteReference.objects.filter(pk=cloud_key).values_list('revision', flat=True).first()
                if current_revision != base_revision:
                    return
                sync_project_repair_state(item)
                cache_project_grant(item, user, fresh_plan)
                _apply_remote_live_snapshot(
                    fresh_plan, item, manifest, source_bytes, book_bytes, user,
                    live_info=info,
                    edge_sheet_hashes=update_meta.get('edge_sheet_hashes'),
                    source_md5=update_meta.get('source_md5', ''),
                    source_size=update_meta.get('source_size', 0),
                    workbook_md5=update_meta.get('workbook_md5', ''),
                )


def _schedule_remote_live_poll(plan_id, cloud_id, cloud_key):
    from .engine import active_directory

    now = time.monotonic()
    directory = active_directory
    key = (directory, cloud_key)
    with _live_poll_lock:
        if key in _live_poll_inflight or now - _live_poll_last.get(key, 0.0) < _LIVE_POLL_INTERVAL:
            return
        _live_poll_inflight.add(key)
        _live_poll_last[key] = now

    def worker():
        try:
            _poll_remote_live_once(directory, plan_id, cloud_id, cloud_key)
        except Exception:
            logging.getLogger(__name__).warning('Remote live poll failed for %s', cloud_key, exc_info=True)
        finally:
            connections.close_all()
            with _live_poll_lock:
                _live_poll_inflight.discard(key)
                _live_poll_last[key] = time.monotonic()

    threading.Thread(target=worker, daemon=True, name='live-plan-poll').start()


@require_POST
@api_permissions()
def toggle_auto_save(request, kind, plan_id):
    from mobileApp import live_plans
    from mobileApp.access import is_administrator
    from mobileApp.authorization import can_edit_plan_fully, owns_plan
    from mobileApp.pdf_views import error_response, json_body
    from mobileApp.project_views import get_plan
    from . import hooks
    from .cloud import request as remote
    from .models import RemoteReference

    target_plan = get_plan(kind, plan_id)
    original = target_plan.draft_of if target_plan.draft_of_id else target_plan
    if not (can_edit_plan_fully(request.user, original) and (is_administrator(request.user) or owns_plan(request.user, original))):
        return error_response('Solo un administrador o el dueño del plano puede cambiar el auto guardado.', status=403)
    try:
        enabled = json_body(request).get('auto_save')
        if type(enabled) is not bool:
            raise ValidationError('Indique si desea mantener el auto guardado.')
    except ValidationError as exc:
        return error(exc)
    if not enabled:
        return error_response('El auto guardado es obligatorio en todos los planos y no puede desactivarse.', status=400)
    cloud_id = getattr(original, 'cloud_origin', '') or original.cloud_key
    is_remote = kind == 'pdf' and (
        bool(getattr(original, 'cloud_origin', '')) or RemoteReference.objects.filter(pk=original.cloud_key).exists()
    )
    if is_remote:
        try:
            remote('/projects/' + cloud_id + '/auto-save', {'auto_save': enabled}, method='POST', timeout=10)
        except CloudError as exc:
            return error(exc)
    hooks.cancel_live_backup(original)
    response = live_plans.toggle_auto_save(request, kind, plan_id)
    if response.status_code < 300 and is_remote:
        reference = RemoteReference.objects.filter(pk=original.cloud_key).first()
        if reference:
            meta = dict(reference.metadata or {})
            meta['auto_save'] = enabled
            RemoteReference.objects.filter(pk=original.cloud_key).update(metadata=meta)
        invalidate_cloud_cache()
    return response


@require_GET
def live_plan_changes(request, kind, plan_id):
    from mobileApp import live_plans
    from mobileApp.authorization import can_access_plan
    from mobileApp.models import PdfPlan
    from .models import RemoteReference

    if kind == 'pdf' and request.user.is_authenticated:
        plan = PdfPlan.objects.only('id', 'cloud_key', 'cloud_origin', 'auto_save', 'draft_of_id').filter(
            pk=plan_id, draft_of__isnull=True,
        ).first()
        if plan and can_access_plan(request.user, plan) and (
                plan.cloud_origin or RemoteReference.objects.filter(pk=plan.cloud_key).exists()):
            _schedule_remote_live_poll(plan.pk, plan.cloud_origin or plan.cloud_key, plan.cloud_key)
    return live_plans.changes(request, kind, plan_id)


@require_GET
def cloud_health(request):
    from time import perf_counter
    from . import cloud

    started = perf_counter()
    try:
        cloud.request('/health', timeout=6)
    except CloudError as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=503)
    return JsonResponse({'ok': True, 'latency_ms': int((perf_counter() - started) * 1000)})
