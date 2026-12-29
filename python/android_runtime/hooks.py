import json, logging, re, threading
from time import monotonic
from uuid import uuid4
from django.db import connections, transaction
from django.db.models.signals import post_save

_live_timers_lock = threading.Lock()
_live_timers = {}


def _live_timer_key(state_id):
    from .engine import active_directory
    return active_directory, state_id


def android_queue_backup(state_id, immediate=False):
    from mobileApp import live_plans
    from .engine import account_scope

    directory, _ = key = _live_timer_key(state_id)
    delay = 0.05 if immediate else 1.2

    def run():
        with _live_timers_lock:
            if _live_timers.get(key) is not timer:
                return
            _live_timers.pop(key, None)
        try:
            with account_scope(directory) as active:
                if active:
                    live_plans.backup(state_id)
        except Exception:
            logging.getLogger(__name__).exception('Pending Android live backup %s', state_id)
        finally:
            connections.close_all()

    with _live_timers_lock:
        previous = _live_timers.get(key)
        if previous is not None:
            if not immediate:
                return
            previous.cancel()
        timer = threading.Timer(delay, run)
        timer.daemon = True
        _live_timers[key] = timer
    timer.start()


def cancel_live_backup(plan):
    from mobileApp import live_plans
    from mobileApp.models import LivePlanState

    state_id = LivePlanState.objects.filter(**live_plans.target(plan)).values_list('pk', flat=True).first()
    if state_id is None:
        return
    key = _live_timer_key(state_id)
    with _live_timers_lock:
        previous = _live_timers.pop(key, None)
        if previous is not None:
            previous.cancel()


def install():
    from mobileApp import terminal_monitor, piece_service, company_brand, tenant_runtime, maintenance_assignments, live_plans
    live_plans.queue_backup = android_queue_backup
    def interface_identity(request):
        from .engine import principal
        if not request.user.is_authenticated:
            return None
        return str(principal['user']['company_id'])+':'+str(principal['user']['principal_id']) if principal else request.user.pk
    tenant_runtime.offline_user_id=interface_identity
    terminal_monitor.is_monitor_enabled = lambda: False
    terminal_monitor.retry_cloud_registrations = lambda *args,**kwargs: None
    terminal_monitor.queue_saved_project_sync = lambda *args,**kwargs: None
    original_brand = company_brand.brand_context
    def brand(company=None):
        from .engine import principal
        if company is None and principal:
            from mobileApp.models import Company
            company=Company.objects.filter(pk=principal['user']['company_id']).first()
        return original_brand(company)
    company_brand.brand_context=brand
    piece_service.refresh_catalog=refresh_catalog
    # Android writes pieces locally. The mobile API only reads the shared catalog.
    piece_service.queue_catalog_sync=lambda: None
    original_eligible_users = maintenance_assignments.eligible_users

    def eligible_users(user=None, *, sync=False):
        if sync or (user is not None and user.is_authenticated):
            refresh_directory()
        return original_eligible_users(user, sync=sync)

    maintenance_assignments.eligible_users = eligible_users
    from mobileApp.models import SavedProject
    post_save.connect(saved_project,sender=SavedProject,weak=False,dispatch_uid='android-durable-save')


directory_expiry = {}
catalog_checks = {}


def refresh_catalog(*, force=False):
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from mobileApp.piece_service import import_catalog
    from .cloud import CloudError, request
    from .engine import active_directory, current_user

    if not current_user():
        return
    last_check, last_revision = catalog_checks.get(active_directory, (0, ''))
    if not force and monotonic() - last_check < 60:
        return
    try:
        info = request('/catalog', timeout=5)
        if info['revision'] != last_revision:
            content = None
            if info['file'] and info['index']:
                with TemporaryDirectory() as directory:
                    book = Path(directory) / 'piezas.xlsx'
                    request('/files/' + info['file'], output=book, timeout=15)
                    if book.stat().st_size <= 100 * 1024 * 1024:
                        content = book.read_bytes()
                if content is None:
                    return
            import_catalog(info['index'], content, info['deleted'])
        catalog_checks[active_directory] = monotonic(), info['revision']
    except CloudError:
        # Existing pieces and edits stay available on the device.
        catalog_checks[active_directory] = monotonic(), last_revision


def cache_category(item):
    from mobileApp.models import ButtonCategory

    category = (ButtonCategory.objects.filter(pk=item['id']).first()
                or ButtonCategory.objects.filter(name__iexact=item['name']).first()
                or ButtonCategory(pk=item['id']))
    category.name = item['name']
    category.maintenance_required = item['maintenance_required']
    category.save()
    return category


def _directory_cache_path():
    from .engine import active_directory
    return active_directory / 'directory.json' if active_directory else None


def refresh_directory():
    from uuid import uuid4
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Permission
    from mobileApp.models import UserProfile
    from .cloud import CloudError, request
    from .engine import active_directory, current_user

    actor = current_user()
    if actor is None or monotonic() < directory_expiry.get(active_directory, 0):
        return
    try:
        data = request('/directory', timeout=5)
    except CloudError:
        return
    if not isinstance(data, dict) or not isinstance(data.get('users'), list):
        return
    cache_path = _directory_cache_path()
    if cache_path is not None:
        temporary = cache_path.with_name('directory-' + uuid4().hex + '.tmp')
        try:
            temporary.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
            temporary.replace(cache_path)
        finally:
            temporary.unlink(missing_ok=True)
    users = get_user_model().objects
    items = data.get('users', [])
    active_usernames = {item['username'] for item in items}
    remote_ruts = {item['username']: item['rut'] for item in items if 'rut' in item}
    permission = Permission.objects.filter(content_type__app_label='mobileApp', codename='administer_application').first()
    with transaction.atomic():
        if remote_ruts:
            cached = UserProfile.objects.exclude(user=actor).select_related('user')
            stale_profiles = [profile.pk for profile in cached if remote_ruts.get(profile.user.username) != profile.rut]
            UserProfile.objects.filter(pk__in=stale_profiles).delete()
        users.exclude(pk=actor.pk).exclude(username__in=active_usernames).update(is_active=False)
        for item in items:
            if item['username'] == actor.username:
                continue
            member, created = users.get_or_create(username=item['username'])
            member.first_name, member.last_name = item['first_name'], item['last_name']
            member.is_active, member.is_staff = item['is_active'], item['role'] == 'administrator'
            if created:
                member.set_unusable_password()
            member.save()
            if permission is not None:
                if member.is_staff:
                    member.user_permissions.add(permission)
                else:
                    member.user_permissions.remove(permission)
            if 'rut' in item:
                UserProfile.objects.update_or_create(user=member, defaults={
                    'rut': item['rut'], 'role': item['role'], 'is_primary_administrator': item['primary_administrator'],
                })
        for item in data.get('categories', []):
            cache_category(item)
    directory_expiry[active_directory] = monotonic() + 60


def android_recipient_catalog(*, include_rut=False):
    from django.contrib.auth import get_user_model
    from mobileApp.maintenance_alerts import account_name
    from mobileApp.models import UserProfile
    from .engine import current_user, principal

    refresh_directory()
    cache_path = _directory_cache_path()
    items = None
    if cache_path is not None and cache_path.is_file():
        try:
            items = json.loads(cache_path.read_text(encoding='utf-8')).get('users')
        except (OSError, ValueError):
            items = None

    company_id = principal['user']['company_id'] if principal else ''
    legacy_company = '25c4e566-ed01-47dd-8107-a715fcd125d2'

    def default_key(username, primary, fallback_pk):
        if company_id and company_id != legacy_company:
            if username == 'company_owner' or primary:
                return f'admin:{company_id}'
            if username.startswith('company_member_'):
                return f"user:{username.removeprefix('company_member_')}"
        return str(fallback_pk)

    def label(name, rut):
        return f'{name} · {rut}' if include_rut and rut else name

    catalog = {}
    if isinstance(items, list):
        users_by_name = {
            user.username: user
            for user in get_user_model().objects.filter(is_active=True).select_related('app_profile')
        }
        for item in items:
            if not item.get('is_active', True):
                continue
            username = item['username']
            member = users_by_name.get(username)
            if member is None:
                continue
            try:
                profile = member.app_profile
            except UserProfile.DoesNotExist:
                profile = UserProfile(
                    user=member, rut=item.get('rut', ''), role=item['role'],
                    is_primary_administrator=bool(item.get('primary_administrator')),
                )
                member._state.fields_cache['app_profile'] = profile
            key = item.get('recipient_key') or default_key(username, profile.is_primary_administrator, member.pk)
            catalog[key] = (member, label(account_name(member), item.get('rut') or profile.rut))
        return catalog

    users = get_user_model().objects.filter(is_active=True).select_related('app_profile').order_by(
        'first_name', 'last_name', 'username',
    )
    actor = current_user()
    for user in users:
        try:
            profile = user.app_profile
        except UserProfile.DoesNotExist:
            profile = None
        if profile is None and actor and user.pk == actor.pk and principal:
            profile = UserProfile(
                user=user, rut=principal['user'].get('rut', ''),
                role=principal['user'].get('role', 'viewer'),
                is_primary_administrator=bool(principal['user'].get('primary_administrator')),
            )
            user._state.fields_cache['app_profile'] = profile
        primary = bool(profile and profile.is_primary_administrator)
        key = default_key(user.username, primary, user.pk)
        catalog[key] = (user, label(account_name(user), profile.rut if profile else ''))
    return catalog

def saved_project(sender, instance, **kwargs):
    from .models import PendingOperation, RemoteReference
    from .engine import principal
    if not principal or getattr(instance, '_skip_cloud_queue', False):
        return
    plan=instance.pdf_plan if instance.pdf_plan_id else instance.cad_plan
    key=plan.cloud_key
    reference=RemoteReference.objects.filter(pk=key).first()
    sector_id = ''
    if instance.saved_by_id:
        from mobileApp.authorization import plan_edit_grant
        _, sector_id = plan_edit_grant(instance.saved_by, plan)
    # Immutable content reference and operation UUID survive process death.
    payload = {
        'saved_id': instance.pk, 'content': instance.__dict__['content'], 'saved_at': instance.saved_at.isoformat(),
        'kind': 'pdf' if instance.pdf_plan_id else 'dxf', 'plan_id': plan.pk, 'name': plan.name,
        'live': bool(getattr(plan, 'auto_save', False)),
        **({'edit_sector_id': sector_id} if sector_id else {}),
        'base_revision': reference.revision if reference else '',
        'base_metadata_revision': str((reference.metadata or {}).get('metadata_revision') or '') if reference else '',
        'cloud_operation_id': str(uuid4()),
        'company_id': principal['user']['company_id'], 'principal_id': principal['user']['principal_id'],
    }
    snap = getattr(instance, '_live_snapshot', None)
    if isinstance(snap, dict) and snap.get('snapshot_format') == 'manifest_v1':
        for field in ('snapshot_format', 'manifest_ref', 'workbook_ref', 'workbook_sha256',
                      'workbook_id', 'workbook_revision', 'source_name', 'source_size', 'pages'):
            if field in snap:
                payload[field] = snap[field]
    if getattr(plan, 'auto_save', False):
        queued = PendingOperation.objects.filter(
            entity=key, kind='project', state='pending', attempts=0,
        ).order_by('-created_at').first()
        if queued is not None:
            queued.payload = payload
            queued.error = ''
            queued.save(update_fields=['payload', 'error'])
        else:
            PendingOperation.objects.create(entity=key, kind='project', payload=payload)
    else:
        PendingOperation.objects.create(entity=key, kind='project', payload=payload)
    sender.objects.filter(pk=instance.pk).update(cloud_status='pending', cloud_stage='local', cloud_progress=0, cloud_error='')
    from .publication import schedule
    transaction.on_commit(schedule)

def html_response(response):
    if 'text/html' not in response.get('Content-Type',''):
        return response
    html=response.content.decode()
    html=re.sub(r'<script[^>]+src="[^"]*/(?:pwa-offline|pwa|device-push)\.js[^\"]*"[^>]*></script>', '', html)
    marker='<script src="/native/transport.js"></script><script src="/native/offline.js"></script><script src="/native/notifications.js" defer></script>'
    if '<script src="/static/mobileApp/mobile-runtime.js' in html:
        html=html.replace('<script src="/static/mobileApp/mobile-runtime.js',marker+'<script src="/static/mobileApp/mobile-runtime.js',1)
    else:
        html=html.replace('</head>',marker.replace(' src=', ' defer src=')+'</head>',1) if '<script' not in html else re.sub(
            r'(<script\b)',lambda match:marker+match.group(1),html,count=1)
    response.content=html.encode()
    response['Content-Length']=str(len(response.content))
    return response
