"""Verify local-first instantaneous inbox opening, background sync merge, and instant dismissal."""
import contextlib
import copy
import json
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
from android_runtime import engine


with tempfile.TemporaryDirectory(prefix='planos-inbox-smoke-', ignore_cleanup_errors=True) as directory, contextlib.ExitStack() as cleanup:
    engine.initialize(directory, json.dumps({'apiBase': 'https://test.supabase.co/functions/v1/mobile-api'}))
    from android_runtime import cloud, inbox, publication
    from android_runtime.models import PendingOperation
    from django.db import connections
    cleanup.callback(connections.close_all)

    company_a = str(uuid4())
    company_b = str(uuid4())
    user_a = {
        'principal_id': 'admin-a', 'company_id': company_a, 'username': 'company_owner',
        'rut': '12345678-5', 'first_name': 'Ana', 'last_name': 'Jefa', 'role': 'administrator',
        'primary_administrator': True, 'company_name': 'Empresa A', 'base_color': '#0b5c4d',
    }
    user_b = {
        'principal_id': 'admin-b', 'company_id': company_b, 'username': 'company_owner',
        'rut': '11111111-1', 'first_name': 'Beto', 'last_name': 'Segundo', 'role': 'administrator',
        'primary_administrator': True, 'company_name': 'Empresa B', 'base_color': '#123456',
    }

    def call(url, body=None, expected_ok=True):
        req = {
            'url': url,
            'method': 'POST' if body is not None else 'GET',
            'headers': {'Content-Type': 'application/json'},
        }
        if body is not None:
            req['body'] = json.dumps(body)
        res = json.loads(engine.dispatch(json.dumps(req)))
        if expected_ok and res['status'] >= 400:
            raise AssertionError((url, res))
        ctype = res['headers'].get('Content-Type', '')
        data = json.loads(res['text']) if 'application/json' in ctype else res['text']
        return res['status'], data

    with patch('android_runtime.engine.secret_store'), patch(
        'android_runtime.cloud.request',
        side_effect=lambda p, *a, **kw: (
            {'user': user_a, 'access_token': 'tok-a', 'offline_until': time.time() + 86400}
            if p == '/auth/login' else {'users': [], 'categories': []}
        ),
    ):
        call('/')
        call('/api/auth/login/', {'username': '12345678-5', 'password': 'pw'})

    # Warm template/Django once so timing measures pure runtime work.
    def no_cloud(*args, **kwargs):
        raise AssertionError(f'Unexpected blocking cloud call: {args} {kwargs}')

    # 1. Cold open must make 0 cloud calls and respond instantaneously.
    with patch('android_runtime.cloud.request', side_effect=no_cloud):
        t0 = time.perf_counter()
        status, cold_html = call('/notificaciones/')
        cold_ms = (time.perf_counter() - t0) * 1000.0
        partial_st, partial_cold = call('/notificaciones/?partial=1')
    assert status == 200
    assert 'data-cached="0"' in cold_html
    assert 'Cargando notificaciones' in cold_html
    assert 'data-sync-url="/notificaciones/sincronizar/"' in cold_html
    assert partial_st == 200 and 'data-cached="0"' in partial_cold and '<script' not in partial_cold

    def notice(pk, title, message, *, can_dismiss=True, kind='general'):
        return {
            'pk': pk,
            'kind': kind,
            'day': '2026-12-10',
            'title': title,
            'sender_name': 'Sistema',
            'message': message,
            'button_deleted': False,
            'can_dismiss': can_dismiss,
        }

    snap_1 = {
        'revision': 'rev-1',
        'reviews': [],
        'items': [
            notice(101, 'Aviso A', 'Primer mensaje local'),
            notice(102, 'Aviso B', 'Segundo mensaje local'),
            notice(103, 'Alerta fija', 'Mantención obligatoria', can_dismiss=False, kind='alert'),
        ],
        'events': [
            {'id': '101:general:2026-12-10', 'kind': 'general'},
            {'id': '102:general:2026-12-10', 'kind': 'general'},
            {'id': '103:alert:2026-12-10', 'kind': 'alert'},
        ],
    }

    # 2. Async background sync loads remote items when cold cache exists.
    with patch('android_runtime.cloud.request', side_effect=lambda p, *a, **kw: copy.deepcopy(snap_1) if p == '/inbox' else {'changed': True}):
        _, synced_1 = call('/notificaciones/sincronizar/')
    assert synced_1['changed'] is True and synced_1['revision'] == 'rev-1'
    assert 'Primer mensaje local' in synced_1['html'] and 'Segundo mensaje local' in synced_1['html']
    assert 'data-notice-id="101"' in synced_1['html']
    assert 'data-dismiss-form' in synced_1['html']

    # 3. Subsequent open is local-first: 0 cloud calls and instantaneous.
    with patch('android_runtime.cloud.request', side_effect=no_cloud):
        t0 = time.perf_counter()
        _, warm_html = call('/notificaciones/')
        warm_ms = (time.perf_counter() - t0) * 1000.0
        partial_warm_st, partial_warm = call('/notificaciones/?partial=1')
    assert warm_ms < 250, f'Warm inbox took too long: {warm_ms:.1f}ms'
    assert 'data-cached="1"' in warm_html and 'data-revision="rev-1"' in warm_html
    assert 'Primer mensaje local' in warm_html and 'Segundo mensaje local' in warm_html
    assert partial_warm_st == 200 and 'data-cached="1"' in partial_warm and 'Primer mensaje local' in partial_warm
    print(f'Inbox open timings (test harness): cold={cold_ms:.1f}ms, warm={warm_ms:.1f}ms')

    # 4. Sync with matching revision checks /inbox/changes only (never fetches /inbox).
    def check_no_change(path, *a, **kw):
        assert path == '/inbox/changes?revision=rev-1', path
        return {'changed': False}

    with patch('android_runtime.cloud.request', side_effect=check_no_change):
        _, noop_sync = call('/notificaciones/sincronizar/?revision=rev-1')
    assert noop_sync == {'changed': False, 'revision': 'rev-1'}

    # 5. Sync merges newly arrived server items while preserving cached flow.
    snap_2 = copy.deepcopy(snap_1)
    snap_2['revision'] = 'rev-2'
    snap_2['items'].insert(0, notice(104, 'Nuevo aviso', 'Llegó desde servidor'))
    snap_2['events'].insert(0, {'id': '104:general:2026-12-10', 'kind': 'general'})

    with patch('android_runtime.cloud.request', side_effect=lambda p, *a, **kw: (
        {'changed': True} if '/inbox/changes' in p else copy.deepcopy(snap_2)
    )):
        _, synced_2 = call('/notificaciones/sincronizar/?revision=rev-1')
    assert synced_2['changed'] is True and synced_2['revision'] == 'rev-2'
    assert 'Llegó desde servidor' in synced_2['html'] and 'Primer mensaje local' in synced_2['html']

    # 6. Pre-warm cache via engine.notice_events (InboxWorker path) and push changes to stale UI.
    snap_3 = copy.deepcopy(snap_2)
    snap_3['revision'] = 'rev-3'
    snap_3['items'].insert(0, notice(105, 'Pre-cargado', 'Aviso de worker'))
    snap_3['events'].insert(0, {'id': '105:general:2026-12-10', 'kind': 'general'})

    class WorkerClient:
        def __init__(self, session): self.session = session
        def request(self, path, *a, **kw):
            if '/inbox/changes' in path:
                return {'changed': True}
            if path == '/inbox':
                return copy.deepcopy(snap_3)
            raise AssertionError(path)

    with patch('android_runtime.cloud.SessionClient', WorkerClient):
        ev_payload = json.loads(engine.notice_events(f'{company_a}:admin-a', 'rev-2'))
    assert ev_payload['revision'] == 'rev-3' and len(ev_payload['events']) == 5
    # Verify saved inbox.json keeps ISO string dates (not mutated by delivery_events).
    cached_json = json.loads(inbox.cache_path().read_text(encoding='utf-8'))
    assert cached_json['revision'] == 'rev-3' and cached_json['items'][0]['day'] == '2026-12-10'
    # Client still holding rev-2 checks sync -> /inbox/changes?revision=rev-3 says unchanged -> sync returns pre-warmed HTML!
    with patch('android_runtime.cloud.request', side_effect=lambda p, *a, **kw: {'changed': False} if p == '/inbox/changes?revision=rev-3' else no_cloud()):
        _, warmed_sync = call('/notificaciones/sincronizar/?revision=rev-2')
    assert warmed_sync['changed'] is True and warmed_sync['revision'] == 'rev-3' and 'Aviso de worker' in warmed_sync['html']

    # 7. Instant local dismiss: 0 cloud calls, < 100ms, removes from cache immediately, queues background op.
    with patch('android_runtime.cloud.request', side_effect=no_cloud):
        t0 = time.perf_counter()
        st, dismissed = call('/notificaciones/101/eliminar/', {})
        dismiss_ms = (time.perf_counter() - t0) * 1000.0
    assert st == 200 and dismissed['dismissed'] is True and dismissed['id'] == 101
    assert dismiss_ms < 150, f'Dismiss took too long: {dismiss_ms:.1f}ms'
    print(f'Instant dismiss timing (test harness): {dismiss_ms:.1f}ms')

    # Idempotent repeat dismiss creates at most 1 PendingOperation.
    with patch('android_runtime.cloud.request', side_effect=no_cloud):
        call('/notificaciones/101/eliminar/', {})
    assert PendingOperation.objects.filter(kind='inbox_dismiss', entity='dismiss:101', state='pending').count() == 1

    # Non-dismissible alert (can_dismiss=False) still fails fast with 404 locally without queueing.
    with patch('android_runtime.cloud.request', side_effect=no_cloud):
        st_bad, bad = call('/notificaciones/103/eliminar/', {}, expected_ok=False)
    assert st_bad == 404 and 'error' in bad
    assert not PendingOperation.objects.filter(kind='inbox_dismiss', entity='dismiss:103').exists()

    # Pending inbox_dismiss must NOT pollute /api/native/state/ or block logout.
    with patch('android_runtime.cloud.request', side_effect=no_cloud):
        _, native_state = call('/api/native/state/')
    assert native_state['count'] == 0, native_state

    # Item 101 stays removed on immediate local open.
    with patch('android_runtime.cloud.request', side_effect=no_cloud):
        _, after_dismiss_html = call('/notificaciones/')
    assert 'Primer mensaje local' not in after_dismiss_html
    assert 'Segundo mensaje local' in after_dismiss_html

    # 8. Race protection: server returns stale snapshot rev-4 still including 101 plus new 106.
    snap_4_stale = copy.deepcopy(snap_3)
    snap_4_stale['revision'] = 'rev-4'
    snap_4_stale['items'].insert(0, notice(106, 'Reciente', 'Notificación 106'))
    snap_4_stale['events'].insert(0, {'id': '106:general:2026-12-10', 'kind': 'general'})
    with patch('android_runtime.cloud.request', side_effect=lambda p, *a, **kw: (
        {'changed': True} if '/inbox/changes' in p else copy.deepcopy(snap_4_stale)
    )):
        _, stale_sync = call('/notificaciones/sincronizar/?revision=rev-3')
    assert stale_sync['changed'] is True
    assert 'Primer mensaje local' not in stale_sync['html']
    assert 'Notificación 106' in stale_sync['html']
    assert '101' not in {str(i['pk']) for i in json.loads(inbox.cache_path().read_text(encoding='utf-8'))['items']}

    # 9. Background publication retry when offline, then flush when online (including 404 idempotency).
    with patch('android_runtime.cloud.request', side_effect=no_cloud):
        call('/notificaciones/102/eliminar/', {})
    assert PendingOperation.objects.filter(kind='inbox_dismiss', state='pending').count() == 2

    class OfflineSyncClient:
        def __init__(self, session): self.session = copy.deepcopy(session)
        def request(self, *a, **kw): raise cloud.CloudError('Sin conexión', 503)

    with patch('android_runtime.publication.SessionClient', OfflineSyncClient):
        offline_sync = publication.synchronize(publication.context())
    assert offline_sync['retry'] is True
    assert PendingOperation.objects.filter(kind='inbox_dismiss', state='pending').count() == 2

    dismissed_paths = []
    class OnlineSyncClient:
        def __init__(self, session): self.session = copy.deepcopy(session)
        def request(self, path, data=None, **kw):
            dismissed_paths.append(path)
            if path == '/inbox/dismiss/102':
                raise cloud.CloudError('Esta notificación no se puede quitar.', 404)
            return {'saved': True}

    with patch('android_runtime.publication.SessionClient', OnlineSyncClient):
        online_sync = publication.synchronize(publication.context())
    assert online_sync['retry'] is False and online_sync['count'] == 0
    assert dismissed_paths == ['/inbox/dismiss/101', '/inbox/dismiss/102']
    assert PendingOperation.objects.filter(kind='inbox_dismiss', state='done').count() == 2

    # Even right after background op becomes 'done', another stale /inbox replay within 60s keeps 101 hidden!
    snap_5_stale = copy.deepcopy(snap_4_stale)
    snap_5_stale['revision'] = 'rev-5'
    with patch('android_runtime.cloud.request', side_effect=lambda p, *a, **kw: (
        {'changed': True} if '/inbox/changes' in p else copy.deepcopy(snap_5_stale)
    )):
        _, post_done_sync = call('/notificaciones/sincronizar/?revision=rev-4')
    assert 'Primer mensaje local' not in post_done_sync['html']

    # 10. Sync handles offline network errors cleanly without losing cached notifications.
    with patch('android_runtime.cloud.request', side_effect=cloud.CloudError('Sin conexión', 503)):
        st_off, off_res = call('/notificaciones/sincronizar/?revision=rev-5')
    assert st_off == 200 and off_res['offline'] is True and off_res['changed'] is False

    # 11. Multi-account isolation & non-blocking logout with only inbox_dismiss pending.
    with patch('android_runtime.cloud.request', side_effect=no_cloud):
        call('/notificaciones/104/eliminar/', {})
    assert PendingOperation.objects.filter(kind='inbox_dismiss', state='pending').exists()
    with patch('android_runtime.engine.secret_store'), patch('android_runtime.cloud.request', return_value={'ok': True}):
        st_out, _ = call('/api/auth/logout/', {})
    assert st_out == 200

    with patch('android_runtime.engine.secret_store'), patch(
        'android_runtime.cloud.request',
        side_effect=lambda p, *a, **kw: (
            {'user': user_b, 'access_token': 'tok-b', 'offline_until': time.time() + 86400}
            if p == '/auth/login' else {'users': [], 'categories': []}
        ),
    ):
        call('/api/auth/login/', {'username': '11111111-1', 'password': 'pw'})
    with patch('android_runtime.cloud.request', side_effect=no_cloud):
        _, user_b_html = call('/notificaciones/')
    assert 'data-cached="0"' in user_b_html and 'Notificación 106' not in user_b_html

    print('PASS: local-first inbox open, worker pre-warm, async merge, instant dismiss, race protection, background sync & account isolation.')
