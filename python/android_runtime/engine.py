"""Concurrent WSGI dispatch with exclusive account switching and fast startup."""
import base64, hashlib, io, json, mimetypes, os, secrets, shutil, threading, time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryFile
from urllib.parse import urlsplit
from uuid import uuid4

lock = threading.RLock()
cookie_lock = threading.Lock()
_state_cond = threading.Condition(threading.Lock())
_active_requests = 0
_switching = False
_migration_sig_cache = None
principal = None
user_id = None
data_root = None
application = None
cookies = {}
config = {}
active_directory = None
thread_state = threading.local()


def _migration_signature():
    global _migration_sig_cache
    if _migration_sig_cache is None:
        import django
        from django.db.migrations.loader import MigrationLoader

        # Chaquopy ships bytecode inside the APK. Use Django's import-based
        # discovery so the stamp describes the migrations it can actually run.
        loader = MigrationLoader(None, load=False)
        loader.load_disk()
        entries = [django.get_version(), *(f'{app}/{name}' for app, name in sorted(loader.disk_migrations))]
        _migration_sig_cache = hashlib.sha256('\n'.join(entries).encode()).hexdigest()
    return _migration_sig_cache


@contextmanager
def _request_scope():
    global _active_requests
    previous = getattr(thread_state, 'in_dispatch', False)
    with _state_cond:
        if not previous:
            while _switching:
                _state_cond.wait()
        _active_requests += 1
    thread_state.in_dispatch = True
    try:
        yield
    finally:
        thread_state.in_dispatch = previous
        with _state_cond:
            _active_requests -= 1
            _state_cond.notify_all()


@contextmanager
def _exclusive_state():
    global _switching
    in_dispatch = bool(getattr(thread_state, 'in_dispatch', False))
    target = 1 if in_dispatch else 0
    with _state_cond:
        while _switching:
            _state_cond.wait()
        _switching = True
        try:
            while _active_requests > target:
                _state_cond.wait()
        except Exception:
            _switching = False
            _state_cond.notify_all()
            raise
    try:
        yield
    finally:
        with _state_cond:
            _switching = False
            _state_cond.notify_all()


def bind_database():
    from django.db import connections
    expected = str(active_directory / 'db.sqlite3')
    if getattr(thread_state, 'database', None) != expected:
        connections.close_all()
        thread_state.database = expected


@contextmanager
def account_scope(directory):
    """Keep the database and media root stable while a background worker uses them."""
    with _request_scope():
        if active_directory != directory:
            yield False
            return
        bind_database()
        yield True


def response_root():
    directory=active_directory/'responses';directory.mkdir(exist_ok=True)
    return directory

def upload_root():
    directory=active_directory/'uploads';directory.mkdir(exist_ok=True)
    return directory


def prune_transfer_cache(directory):
    cutoff = time.time() - 24 * 60 * 60
    for name in ('uploads', 'responses'):
        cache = directory / name
        if not cache.is_dir():
            continue
        for file in cache.iterdir():
            try:
                if file.is_file() and file.stat().st_mtime < cutoff:
                    file.unlink()
            except OSError:
                continue

def secret_store(value=None, clear=False):
    try:
        from java import jclass
        store = jclass('cl.planos.local.SessionStore')
        if clear:
            store.clear()
            return None
        if value is not None:
            store.save(json.dumps(value))
        raw = store.load()
        return json.loads(str(raw)) if raw else None
    except ImportError:
        # Desktop test harness; never package real account sessions into assets.
        path = data_root/'desktop-session.dpapi'
        from .desktop_crypto import protect
        if clear:
            path.unlink(missing_ok=True)
            return None
        if value is not None:
            path.write_bytes(protect(json.dumps(value).encode()))
        return json.loads(protect(path.read_bytes(),decrypt=True)) if path.exists() else None

def initialize(directory, configuration):
    global data_root, config, application
    with lock:
        if application is not None:
            return 'ready'
        data_root = Path(directory).resolve()
        data_root.mkdir(parents=True, exist_ok=True)
        (data_root/'responses').mkdir(exist_ok=True)
        (data_root/'uploads').mkdir(exist_ok=True)
        config = json.loads(configuration)
        key = data_root/'local-secret'
        if not key.exists():
            key.write_text(secrets.token_urlsafe(48))
        os.environ.update(DJANGO_SETTINGS_MODULE='android_runtime.settings', PLANOS_ANDROID_DATA=str(data_root),
                          PLANOS_ANDROID_SECRET=key.read_text(), APP_SHARED_ACCOUNTS='0', APP_TERMINAL_DEBUG='0')
        (data_root/'guest').mkdir(exist_ok=True)
        import django
        django.setup()
        activate(secret_store())
        from django.core.wsgi import get_wsgi_application
        application = get_wsgi_application()
        from .publication import schedule
        schedule()
        return 'ready'

def activate(session):
    global principal, user_id, active_directory
    from django.conf import settings
    from django.db import connections
    from django.core.files.storage import storages, default_storage
    from django.utils.functional import empty
    from django.core.management import call_command
    from django.contrib.auth import get_user_model
    from mobileApp.models import UserProfile, Company, CompanyBrand
    with _exclusive_state():
        identity = session.get('user') if session else None
        namespace = hashlib.sha256((str(identity['company_id']) + '/' + str(identity['principal_id'])).encode()).hexdigest() if identity else 'guest'
        directory = data_root / namespace
        directory.mkdir(exist_ok=True)
        active_directory = directory
        prune_transfer_cache(directory)
        db_file = directory / 'db.sqlite3'
        settings.DATABASES['default']['NAME'] = db_file
        connections.close_all()
        connections['default'].settings_dict['NAME'] = db_file
        thread_state.database = str(db_file)
        settings.MEDIA_ROOT = directory / 'media'
        settings.MEDIA_ROOT.mkdir(exist_ok=True)
        storages._storages.clear()
        default_storage._wrapped = empty
        stamp_file = directory / '.migrated-stamp'
        signature = _migration_signature()
        needs_migrate = not db_file.is_file()
        if not needs_migrate:
            try:
                needs_migrate = stamp_file.read_text(encoding='utf-8').strip() != signature
            except OSError:
                needs_migrate = True
        if needs_migrate:
            call_command('migrate', interactive=False, verbosity=0)
            stamp_file.write_text(signature, encoding='utf-8')
        principal, user_id = session, None
        with cookie_lock:
            cookies.clear()
        if identity:
            user, _ = get_user_model().objects.get_or_create(username=identity['username'])
            user.first_name, user.last_name = identity.get('first_name', ''), identity.get('last_name', '')
            user.is_staff = identity['role'] == 'administrator'
            user.is_superuser = False
            user.set_unusable_password()
            user.save()
            UserProfile.objects.filter(rut=identity['rut']).exclude(user=user).delete()
            UserProfile.objects.update_or_create(user=user, defaults={'rut': identity['rut'], 'role': identity['role'],
                        'is_primary_administrator': bool(identity.get('primary_administrator', False)),
                        'can_delete_plans': bool(identity.get('can_delete_plans', False) or identity.get('primary_administrator', False))})
            user_id = user.pk
            if user.is_staff:
                from django.contrib.auth.models import Permission
                user.user_permissions.add(Permission.objects.get(content_type__app_label='mobileApp', codename='administer_application'))
            else:
                user.user_permissions.clear()
            company, _ = Company.objects.update_or_create(pk=identity['company_id'], defaults={'name': identity['company_name'],
                        'slug': 'current-company', 'status': 'pending_storage', 'drive_ready': True})
            CompanyBrand.objects.update_or_create(company=company, defaults={'base_color': identity.get('base_color', ''),
                        'revision': identity.get('brand_revision', 1), 'logo_png': base64.b64decode(identity.get('logo_base64', ''))})
            from mobileApp.models import PdfPlan, Plan
            PdfPlan.objects.filter(draft_of__isnull=True, auto_save=False).update(auto_save=True)
            Plan.objects.filter(draft_of__isnull=True, auto_save=False).update(auto_save=True)
            from mobileApp.live_plans import resume_backups
            resume_backups()
        return identity

def current_user():
    if user_id is None:
        return None
    from django.contrib.auth import get_user_model
    return get_user_model().objects.select_related('app_profile').filter(pk=user_id,is_active=True).first()

def renew_session(session):
    """Refresh authority without changing the active device database or cookies."""
    from django.db import transaction

    global principal
    with _exclusive_state():
        bind_database()
        identity=session['user']
        if (not principal or identity['company_id']!=principal['user']['company_id']
                or identity['principal_id']!=principal['user']['principal_id']):
            raise ValueError('La sesión pertenece a otra cuenta.')
        user=current_user()
        if user:
            from mobileApp.models import UserProfile
            with transaction.atomic():
                user.first_name=identity.get('first_name','')
                user.last_name=identity.get('last_name','')
                user.is_staff=identity['role']=='administrator'
                user.save(update_fields=['first_name','last_name','is_staff'])
                UserProfile.objects.filter(rut=identity['rut']).exclude(user=user).delete()
                UserProfile.objects.filter(user=user).update(rut=identity['rut'], role=identity['role'],
                    is_primary_administrator=bool(identity.get('primary_administrator')),
                    can_delete_plans=bool(identity.get('can_delete_plans', False) or identity.get('primary_administrator')))
                from django.contrib.auth.models import Permission
                if user.is_staff:
                    user.user_permissions.add(Permission.objects.get(content_type__app_label='mobileApp', codename='administer_application'))
                else:
                    user.user_permissions.clear()
        secret_store(session)
        principal=session

def online_session():
    if not principal:
        raise ValueError('Inicia sesión para sincronizar.')
    return principal


def notice_events(previous_owner='', revision=''):
    import copy
    from urllib.parse import urlencode
    from django.db import connections
    from .cloud import CloudError, SessionClient
    from . import inbox

    with lock:
        value = copy.deepcopy(principal)
        directory = active_directory
    if not value or directory is None:
        return json.dumps({'owner': ''})
    identity = value['user']
    owner = str(identity['company_id']) + ':' + str(identity['principal_id'])
    client = SessionClient(value)
    try:
        if previous_owner == owner and revision:
            result = client.request('/inbox/changes?' + urlencode({'revision': revision}), timeout=8)
            if not result['changed']:
                return json.dumps({'owner': owner, 'revision': revision})
        epoch_before = inbox.current_dismiss_epoch()
        result = client.request('/inbox', timeout=15)
    except CloudError as exc:
        if exc.status in (401, 403):
            return json.dumps({'owner': ''})
        raise
    with account_scope(directory) as active:
        if not active:
            return json.dumps({'owner': ''})
        with lock:
            current = principal['user'] if principal else {}
            if identity['principal_id'] != current.get('principal_id') or identity['company_id'] != current.get('company_id'):
                return json.dumps({'owner': ''})
        try:
            filtered = inbox.save_remote_snapshot(result, directory=directory, epoch_before=epoch_before)
            return json.dumps(
                {
                    'owner': owner,
                    'revision': filtered.get('revision', ''),
                    'events': list(inbox.delivery_events(copy.deepcopy(filtered))),
                },
                ensure_ascii=False,
            )
        finally:
            connections.close_all()

def dispatch(message):
    with _request_scope():
        try:
            return json.dumps(_dispatch(json.loads(message)), ensure_ascii=False)
        except Exception:
            import logging
            logging.getLogger(__name__).exception('Local request failed')
            return json.dumps({'status':500,'headers':{'Content-Type':'application/json'},'text':json.dumps({'error':'No se pudo completar la operación local. Los documentos guardados se conservan.'})})

def multipart_body(parts, boundary):
    directory = upload_root()
    body = TemporaryFile(dir=directory)
    used_uploads = set()
    try:
        for item in parts:
            name = item['name'].replace('"','').replace('\r','').replace('\n','')
            body.write(('--'+boundary+'\r\nContent-Disposition: form-data; name="'+name+'"').encode())
            if 'file' in item:
                file = (directory/item['file']).resolve()
                if file.parent != directory or not file.name or any(c not in '0123456789abcdef' for c in file.name):
                    raise ValueError('Invalid upload')
                raw_name = item.get('filename')
                filename = '' if raw_name == '' else Path(raw_name or 'file').name.replace('"','').replace('\r','').replace('\n','')
                body.write(('; filename="'+filename+'"\r\nContent-Type: '+item.get('type','application/octet-stream')+'\r\n\r\n').encode())
                with file.open('rb') as original:
                    shutil.copyfileobj(original,body)
                used_uploads.add(file)
            else:
                body.write(('\r\n\r\n'+str(item.get('value',''))).encode())
            body.write(b'\r\n')
        body.write(('--'+boundary+'--\r\n').encode())
        size = body.tell()
        body.seek(0)
        for file in used_uploads:
            file.unlink(missing_ok=True)
        return body, size
    except Exception:
        body.close()
        raise


def _dispatch(request):
    bind_database()
    from django.core.handlers.wsgi import WSGIRequest
    from django.core.wsgi import get_wsgi_application
    path = urlsplit(request['url'])
    if path.scheme and (path.scheme != 'https' or path.netloc != 'appassets.androidplatform.net'):
        raise ValueError('Origin not allowed')
    if path.path.startswith('/__local_file/'):
        identifier = path.path.rsplit('/',1)[1]
        if not identifier or any(c not in '0123456789abcdef' for c in identifier):
            raise ValueError('Invalid file')
        file = response_root()/identifier
        return {'status':200,'headers':{'Content-Type':'application/octet-stream'},'file':str(file)}
    content_type = request.get('headers',{}).get('Content-Type', request.get('headers',{}).get('content-type',''))
    if request.get('multipart') is not None:
        boundary = 'planos-' + uuid4().hex
        body_stream, size = multipart_body(request['multipart'], boundary)
        content_type = 'multipart/form-data; boundary='+boundary
    else:
        body = request.get('body','').encode()
        size = len(body)
        body_stream = io.BytesIO(body)
    with cookie_lock:
        cookie_header = '; '.join(f'{k}={v}' for k, v in cookies.items())
        csrf_value = cookies.get('csrftoken')
    environ = {'REQUEST_METHOD':request.get('method','GET'),'PATH_INFO':path.path or '/',
               'QUERY_STRING':path.query,'SERVER_NAME':'appassets.androidplatform.net','SERVER_PORT':'443',
               'SERVER_PROTOCOL':'HTTP/1.1','wsgi.version':(1,0),'wsgi.url_scheme':'https',
               'wsgi.input':body_stream,'wsgi.errors':io.StringIO(),'wsgi.multithread':True,
               'wsgi.multiprocess':False,'wsgi.run_once':False,'CONTENT_TYPE':content_type,
               'CONTENT_LENGTH':str(size),'HTTP_HOST':'appassets.androidplatform.net',
               'HTTP_COOKIE':cookie_header}
    for key,value in request.get('headers',{}).items():
        if key.lower() not in ('host','cookie','content-length','content-type','authorization'):
            environ['HTTP_'+key.upper().replace('-','_')] = value
    # The native caller is restricted to the packaged main-frame origin. Keep
    # Django's normal CSRF checks as a second layer, including multipart POSTs.
    environ['HTTP_ORIGIN']='https://appassets.androidplatform.net'
    environ['HTTP_REFERER']='https://appassets.androidplatform.net/'
    if csrf_value:
        environ['HTTP_X_CSRFTOKEN']=csrf_value
    captured = {}
    def start_response(status, headers, exc_info=None):
        captured['status'] = int(status.split()[0])
        captured['headers'] = dict(headers)
        from http.cookies import SimpleCookie
        for key,value in headers:
            if key.lower() == 'set-cookie':
                cookie = SimpleCookie(); cookie.load(value)
                with cookie_lock:
                    for name,morsel in cookie.items():
                        cookies[name] = morsel.value
    identifier = uuid4().hex
    file = None
    stream = None
    buf = io.BytesIO()
    in_memory_limit = 2 * 1024 * 1024
    is_text = None
    buf_size = 0
    try:
        result = application(environ,start_response)
        try:
            for chunk in result:
                if is_text is None:
                    media = next((hv.lower() for hk, hv in captured.get('headers', {}).items() if hk.lower() == 'content-type'), '')
                    is_text = any(x in media for x in ('json', 'text/', 'javascript', 'xml', 'svg'))
                if stream is None and is_text and buf_size + len(chunk) <= in_memory_limit:
                    buf.write(chunk)
                    buf_size += len(chunk)
                else:
                    if stream is None:
                        file = response_root()/identifier
                        stream = file.open('wb')
                        if buf_size:
                            stream.write(buf.getvalue())
                            buf = io.BytesIO()
                    stream.write(chunk)
        finally:
            result.close()
            if stream is not None:
                stream.close()
    finally:
        body_stream.close()
    if file is None:
        captured['text'] = buf.getvalue().decode('utf-8')
        return captured
    media = next((hv.lower() for hk, hv in captured.get('headers', {}).items() if hk.lower() == 'content-type'), '')
    if any(x in media for x in ('json','text/','javascript','xml','svg')) and file.stat().st_size <= 8*1024*1024:
        captured['text'] = file.read_text(encoding='utf-8')
        file.unlink()
    else:
        captured['file'] = str(file)
        captured['fileUrl'] = '/__local_file/'+identifier
    return captured

def resource(url):
    return dispatch(json.dumps({'url':url,'method':'GET'}))

def upload_chunk(identifier, encoded, last=False, expected_user=''):
    with lock:
        if not identifier or any(c not in '0123456789abcdef' for c in identifier):
            raise ValueError('Invalid upload identifier')
        actual=(str(principal['user']['company_id'])+':'+str(principal['user']['principal_id'])) if principal else ''
        if expected_user and expected_user != actual:
            raise ValueError('La sesión cambió durante la importación.')
        path = upload_root()/identifier
        if path.exists() and path.stat().st_size > 100*1024*1024:
            raise ValueError('El documento supera 100 MB.')
        with path.open('ab') as stream:
            stream.write(base64.b64decode(encoded,validate=True))
        return identifier

def sync():
    from .publication import schedule
    schedule(force=True)
    return json.dumps({'syncing':True,'message':'Sincronización iniciada. Puedes seguir utilizando tus planos.'})

def sync_now():
    from .publication import synchronize
    return json.dumps(synchronize())
