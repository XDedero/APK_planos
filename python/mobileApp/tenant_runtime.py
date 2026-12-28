"""Bind a verified company account to its private drawing workspace."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
import re
import sys
from threading import Lock
from time import monotonic
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.conf import settings
from django.db import DatabaseError, close_old_connections, connection, transaction


workspace = ContextVar('company_workspace', default=None)
schema_override = ContextVar('company_schema_override', default=None)
_provisioner = ThreadPoolExecutor(max_workers=1, thread_name_prefix='company-provision')
_provision_lock = Lock()
_provision_jobs = {}
_ACCESS_TOKEN_CACHE = {}
_ACCESS_TOKEN_LOCK = Lock()
_MAX_ACCESS_TOKENS = 64
_DRIVE_CACHE = {}
_DRIVE_CACHE_LOCK = Lock()
_DRIVE_CACHE_TTL = 60.0
_MAX_DRIVE_CACHE = 128
_READY_SCHEMAS = set()
_READY_LOCK = Lock()
_MAX_READY_SCHEMAS = 512
_LEGACY_DISABLED_LOCK = Lock()
_LEGACY_DISABLED_CACHE = None
_LEGACY_DISABLED_TTL = 30.0


def _runtime_cache_enabled():
    return 'test' not in sys.argv


def invalidate_legacy_workspace_cache():
    global _LEGACY_DISABLED_CACHE
    with _LEGACY_DISABLED_LOCK:
        _LEGACY_DISABLED_CACHE = None


def invalidate_company_drive_cache(company_id=None):
    from .models import RELONCAVI_COMPANY_ID
    if company_id is None or str(company_id) == str(RELONCAVI_COMPANY_ID):
        invalidate_legacy_workspace_cache()
    with _DRIVE_CACHE_LOCK:
        if company_id is None:
            _DRIVE_CACHE.clear()
        else:
            prefix = f'{company_id}:'
            for k in [key for key in _DRIVE_CACHE if key == str(company_id) or key.startswith(prefix)]:
                _DRIVE_CACHE.pop(k, None)


def _cached_drive_credentials(company_key, credentials):
    if not credentials or not credentials.get('refresh_token') or not credentials.get('client_id') or not credentials.get('client_secret'):
        return credentials
    refresh_hash = hashlib.sha256(credentials['refresh_token'].encode('utf-8')).hexdigest()
    cache_key = (str(company_key or ''), credentials['client_id'], refresh_hash)
    now = monotonic()
    with _ACCESS_TOKEN_LOCK:
        cached = _ACCESS_TOKEN_CACHE.get(cache_key)
        if cached and cached[1] - now > 180:
            return {**credentials, 'access_token': cached[0]}
    try:
        body = urlencode({
            'client_id': credentials['client_id'],
            'client_secret': credentials['client_secret'],
            'refresh_token': credentials['refresh_token'],
            'grant_type': 'refresh_token',
        }).encode('utf-8')
        req = Request(
            'https://oauth2.googleapis.com/token',
            data=body,
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            method='POST',
        )
        with urlopen(req, timeout=10) as response:
            payload = json.loads(response.read().decode('utf-8'))
        token = str(payload.get('access_token') or '').strip()
        expires_in = int(payload.get('expires_in', 3600) or 3600)
    except Exception:
        return credentials
    if not token:
        return credentials
    with _ACCESS_TOKEN_LOCK:
        cutoff = monotonic() + 180
        for stale in [k for k, v in _ACCESS_TOKEN_CACHE.items() if v[1] <= cutoff]:
            _ACCESS_TOKEN_CACHE.pop(stale, None)
        while len(_ACCESS_TOKEN_CACHE) >= _MAX_ACCESS_TOKENS:
            _ACCESS_TOKEN_CACHE.pop(next(iter(_ACCESS_TOKEN_CACHE)), None)
        _ACCESS_TOKEN_CACHE[cache_key] = (token, monotonic() + expires_in)
    return {**credentials, 'access_token': token}


@dataclass(frozen=True)
class Workspace:
    schema: str
    company_id: str
    brand: dict
    drive: dict = field(repr=False)


def schema_name(company_id):
    return 'tenant_' + company_id.hex


def legacy_workspace_disabled():
    """The legacy Django workspace has no company session of its own."""
    global _LEGACY_DISABLED_CACHE
    if not settings.PLANOS_CLOUD_MODE:
        return False
    use_cache = _runtime_cache_enabled()
    if use_cache:
        now = monotonic()
        with _LEGACY_DISABLED_LOCK:
            if _LEGACY_DISABLED_CACHE is not None and now - _LEGACY_DISABLED_CACHE[0] < _LEGACY_DISABLED_TTL:
                return _LEGACY_DISABLED_CACHE[1]
    from .models import Company, RELONCAVI_COMPANY_ID
    disabled = Company.objects.filter(pk=RELONCAVI_COMPANY_ID, status=Company.Status.ARCHIVED).exists()
    if use_cache:
        with _LEGACY_DISABLED_LOCK:
            _LEGACY_DISABLED_CACHE = (monotonic(), disabled)
    return disabled


def drive_environment():
    use_cache = bool(settings.PLANOS_CLOUD_MODE and 'test' not in sys.argv)
    company = workspace.get()
    if company is None:
        if legacy_workspace_disabled():
            from .cloud_projects import CloudUnavailable
            raise CloudUnavailable('El almacenamiento de Reloncaví fue desvinculado.')
        if settings.PLANOS_CLOUD_MODE:
            from .drive_credentials import registered_credentials
            from .models import RELONCAVI_COMPANY_ID
            credentials = registered_credentials(RELONCAVI_COMPANY_ID)
            if credentials is not None:
                if use_cache:
                    credentials = _cached_drive_credentials(RELONCAVI_COMPANY_ID, credentials)
                return {**os.environ, 'PLANOS_COMPANY_DRIVE': json.dumps({'legacy': True, 'credentials': credentials})}
        return None
    drive = company.drive
    if use_cache and isinstance(drive, dict) and drive.get('credentials'):
        drive = {**drive, 'credentials': _cached_drive_credentials(company.company_id, drive['credentials'])}
    return {**os.environ, 'PLANOS_COMPANY_DRIVE': json.dumps(drive)}


def capture_workspace(callback):
    context = copy_context()
    return lambda *args, **kwargs: context.run(callback, *args, **kwargs)


def load_drive(company_id, connection_info):
    if connection_info is None:
        return None
    try:
        from .drive_credentials import registered_credentials
        registered = registered_credentials(company_id, connection_info.account_id)
        if registered is not None:
            payload = {**registered, 'company_id': str(company_id)}
        elif connection_info.drive_secret_id:
            with connection.cursor() as cursor:
                cursor.execute('SELECT decrypted_secret FROM vault.decrypted_secrets WHERE id=%s AND name=%s',
                               [connection_info.drive_secret_id, f'planos_drive_{company_id.hex}'])
                secret = cursor.fetchone()
            if not secret:
                return None
            payload = json.loads(secret[0])
        else:
            key = os.environ.get('PANEL_DRIVE_ENCRYPTION_KEY', '').strip()
            if not key:
                return None
            from cryptography.fernet import Fernet, InvalidToken
            try:
                payload = json.loads(Fernet(key.encode()).decrypt(bytes(connection_info.encrypted_credentials)))
            except InvalidToken:
                return None
        folders = {role: connection_info.folder_ids[role] for role in ('pdf', 'excel', 'originals')}
        folders['root'] = connection_info.root_id
        if payload.get('company_id') != str(company_id):
            return None
        if len(set(folders.values())) != len(folders) or not all(
            re.fullmatch(r'[A-Za-z0-9_-]{8,128}', value) for value in folders.values()
        ):
            return None
        credentials = {name: payload[name] for name in ('client_id', 'client_secret', 'refresh_token')}
        if not all(isinstance(value, str) and value.strip() for value in credentials.values()):
            return None
        return {'credentials': credentials, 'folders': folders}
    except DatabaseError as exc:
        logging.getLogger(__name__).error('Company storage secret unavailable (%s).', type(exc).__name__)
        return None
    except (KeyError, ValueError, TypeError, AttributeError):
        return None


@contextmanager
def using_schema(schema):
    from psycopg import sql

    previous = schema_override.get() or settings.PLANOS_DATABASE_SCHEMA
    token = schema_override.set(schema)
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(schema)))
        yield
    finally:
        schema_override.reset(token)
        if connection.connection is not None:
            try:
                with connection.cursor() as cursor:
                    cursor.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(previous)))
            except Exception:
                connection.close()
                raise


def workspace_is_ready(schema):
    with connection.cursor() as cursor:
        cursor.execute('SELECT to_regclass(%s)', [schema + '.workspace_ready'])
        return cursor.fetchone()[0] is not None


def _cached_workspace_ready(schema):
    if not _runtime_cache_enabled():
        return workspace_is_ready(schema)
    with _READY_LOCK:
        if schema in _READY_SCHEMAS:
            return True
    ready = workspace_is_ready(schema)
    if ready:
        with _READY_LOCK:
            if len(_READY_SCHEMAS) >= _MAX_READY_SCHEMAS:
                _READY_SCHEMAS.clear()
            _READY_SCHEMAS.add(schema)
    return ready


def _cached_company_drive(company_id, connection_loader):
    if not _runtime_cache_enabled():
        return load_drive(company_id, connection_loader())
    key = str(company_id)
    now = monotonic()
    with _DRIVE_CACHE_LOCK:
        cached = _DRIVE_CACHE.get(key)
        if cached and now - cached[0] < _DRIVE_CACHE_TTL:
            return cached[1]
    drive = load_drive(company_id, connection_loader())
    if drive is not None:
        with _DRIVE_CACHE_LOCK:
            for stale in [k for k, v in _DRIVE_CACHE.items() if now - v[0] >= _DRIVE_CACHE_TTL]:
                _DRIVE_CACHE.pop(stale, None)
            if len(_DRIVE_CACHE) >= _MAX_DRIVE_CACHE:
                _DRIVE_CACHE.pop(next(iter(_DRIVE_CACHE)), None)
            _DRIVE_CACHE[key] = (monotonic(), drive)
    return drive


def schedule_workspace(schema):
    from .management.commands.prepare_company_workspaces import prepare_workspace

    def provision():
        close_old_connections()
        try:
            prepare_workspace(schema, only_if_missing=True)
        except Exception as exc:
            logging.getLogger(__name__).error('Company workspace preparation failed (%s).', type(exc).__name__)
        finally:
            close_old_connections()
            with _provision_lock:
                _provision_jobs[schema] = monotonic() + 30

    with _provision_lock:
        if monotonic() < _provision_jobs.get(schema, 0):
            return
        _provision_jobs[schema] = float('inf')
        _provisioner.submit(provision)


def resolve_workspace(account, *, include_brand=False, prepare=False):
    from .company_brand import brand_context
    from .models import CompanyDriveConnection

    if not settings.PLANOS_CLOUD_MODE:
        return None, False
    schema = schema_name(account.company_id)
    drive = _cached_company_drive(
        account.company_id,
        lambda: CompanyDriveConnection.objects.filter(company_id=account.company_id).first(),
    )
    if drive is None:
        return None, False
    if not _cached_workspace_ready(schema):
        if prepare:
            schedule_workspace(schema)
        return None, True
    brand = brand_context(account.company) if include_brand else {}
    return Workspace(schema, str(account.company_id), brand, drive), False


def workspace_user(account):
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Permission
    from .models import CompanyAdminSetup, UserProfile

    owner = isinstance(account, CompanyAdminSetup)
    role = UserProfile.Role.ADMINISTRATOR if owner else account.role
    username = 'company_owner' if owner else f'company_member_{account.pk}'
    is_staff = role == UserProfile.Role.ADMINISTRATOR
    user_model = get_user_model()
    existing = user_model.objects.select_related('app_profile').filter(username=username).first()
    if existing is not None:
        profile = getattr(existing, 'app_profile', None)
        if (
            profile is not None
            and existing.first_name == account.first_name
            and existing.last_name == account.last_name
            and existing.is_staff == is_staff
            and profile.rut == account.rut
            and profile.role == role
        ):
            return existing

    with transaction.atomic():
        user, created = user_model.objects.select_for_update().get_or_create(username=username)
        values = {'first_name': account.first_name, 'last_name': account.last_name, 'is_staff': is_staff}
        if created or any(getattr(user, name) != value for name, value in values.items()):
            for name, value in values.items():
                setattr(user, name, value)
            user.set_unusable_password()
            user.save()
        profile, profile_created = UserProfile.objects.select_for_update().get_or_create(
            user=user, defaults={'rut': account.rut, 'role': role, 'is_primary_administrator': owner})
        role_changed = profile.role != role
        if profile.rut != account.rut or role_changed:
            profile.rut, profile.role = account.rut, role
            profile.save(update_fields=['rut', 'role'])
        profile.user = user
        if profile_created or role_changed:
            permission = Permission.objects.get(content_type__app_label='mobileApp', codename='administer_application')
            if role == UserProfile.Role.ADMINISTRATOR:
                user.user_permissions.add(permission)
            elif role_changed:
                user.user_permissions.remove(permission)
        return user


def offline_user_id(request):
    if not request.user.is_authenticated:
        return None
    company = workspace.get()
    return f'{company.company_id}:{request.user.pk}' if company else request.user.pk


class CompanyWorkspaceMiddleware:
    """Resolve the central login before any company drawing query can run."""

    central_paths = frozenset({
        '/api/auth/login/', '/api/auth/logout/', '/empresa/', '/empresa/salir/',
        '/marca/logo.png', '/manifest.webmanifest',
        '/service-worker.js', '/healthz/',
    })

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from django.contrib.auth import logout
        from .company_access import SESSION_KEY, current_account

        if (request.user.is_authenticated and SESSION_KEY not in request.session
                and not request.path.startswith('/admin/') and legacy_workspace_disabled()):
            logout(request)
        if (request.path in self.central_paths or request.path.startswith(('/marca/icono/', '/admin/'))
                or SESSION_KEY not in request.session):
            return self.get_response(request)
        account = current_account(request)
        if account is None:
            return self.get_response(request)
        company, _ = resolve_workspace(account, include_brand=request.path in (
            '/', '/administracion/', '/administracion/notificaciones/', '/api/auth/session/', '/notificaciones/',
            '/mi-cuenta/contrasena/',
        ))
        if company is None:
            return self.get_response(request)
        token = workspace.set(company)
        try:
            with using_schema(company.schema):
                request.company_account = account
                request.user = workspace_user(account)
                return self.get_response(request)
        finally:
            workspace.reset(token)
