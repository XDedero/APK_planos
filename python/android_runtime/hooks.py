import json, re
from time import monotonic
from django.db import transaction
from django.db.models.signals import post_save

def install():
    from mobileApp import terminal_monitor, piece_service, company_brand, tenant_runtime, maintenance_assignments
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

    def eligible_users(user=None):
        if user is not None and user.is_staff:
            refresh_directory()
        return original_eligible_users(user)

    maintenance_assignments.eligible_users = eligible_users
    from mobileApp.models import SavedProject
    post_save.connect(saved_project,sender=SavedProject,weak=False,dispatch_uid='android-durable-save')


directory_expiry = {}
catalog_checks = {}


def refresh_catalog():
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from mobileApp.piece_service import import_catalog
    from .cloud import CloudError, request
    from .engine import active_directory, current_user

    if not current_user():
        return
    last_check, last_revision = catalog_checks.get(active_directory, (0, ''))
    if monotonic() - last_check < 60:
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


def refresh_directory():
    from django.contrib.auth import get_user_model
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
    users = get_user_model().objects
    items = data.get('users', [])
    remote_ruts = {item['username']: item['rut'] for item in items}
    with transaction.atomic():
        cached = UserProfile.objects.exclude(user=actor).select_related('user')
        stale_profiles = [profile.pk for profile in cached if remote_ruts.get(profile.user.username) != profile.rut]
        UserProfile.objects.filter(pk__in=stale_profiles).delete()
        users.exclude(pk=actor.pk).exclude(username__in=remote_ruts).update(is_active=False)
        for item in items:
            if item['username'] == actor.username:
                continue
            member, created = users.get_or_create(username=item['username'])
            member.first_name, member.last_name = item['first_name'], item['last_name']
            member.is_active, member.is_staff = item['is_active'], item['role'] == 'administrator'
            if created:
                member.set_unusable_password()
            member.save()
            UserProfile.objects.update_or_create(user=member, defaults={
                'rut': item['rut'], 'role': item['role'], 'is_primary_administrator': item['primary_administrator'],
            })
        for item in data.get('categories', []):
            cache_category(item)
    directory_expiry[active_directory] = monotonic() + 60

def saved_project(sender, instance, **kwargs):
    from .models import PendingOperation, RemoteReference
    from .engine import principal
    if not principal:
        return
    plan=instance.pdf_plan if instance.pdf_plan_id else instance.cad_plan
    key=plan.cloud_key
    reference=RemoteReference.objects.filter(pk=key).first()
    # Immutable content reference and operation UUID survive process death.
    PendingOperation.objects.create(entity=key,kind='project',payload={
        'saved_id':instance.pk,'content':instance.__dict__['content'],'saved_at':instance.saved_at.isoformat(),
        'kind':'pdf' if instance.pdf_plan_id else 'dxf','plan_id':plan.pk,'name':plan.name,
        'base_revision':reference.revision if reference else '',
        'company_id':principal['user']['company_id'],'principal_id':principal['user']['principal_id']})
    sender.objects.filter(pk=instance.pk).update(cloud_status='pending',cloud_stage='local',cloud_progress=0,cloud_error='')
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
