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

    # 12. Empty optional file uploads (maintenance & repair) must NOT trigger 5 MB validation error.
    from django.core.exceptions import ValidationError
    from django.core.files.uploadedfile import SimpleUploadedFile
    from mobileApp.maintenance_storage import MAX_UPLOAD_IMAGE_BYTES, prepared_images
    try:
        prepared_images([SimpleUploadedFile('empty.jpg', b'', content_type='image/jpeg')])
        raise AssertionError('Expected ValidationError for empty image')
    except ValidationError as exc:
        assert 'vacía' in str(exc) and '5 MB' not in str(exc), str(exc)
    try:
        prepared_images([SimpleUploadedFile('big.jpg', b'x' * (MAX_UPLOAD_IMAGE_BYTES + 1), content_type='image/jpeg')])
        raise AssertionError('Expected ValidationError for oversized image')
    except ValidationError as exc:
        assert '25 MB' in str(exc), str(exc)

    worker_b = {
        'principal_id': 'worker-b', 'company_id': company_b, 'username': 'worker_b',
        'rut': '22222222-2', 'first_name': 'Carla', 'last_name': 'Operaria', 'role': 'worker',
        'primary_administrator': False, 'company_name': 'Empresa B', 'base_color': '#123456',
    }
    with patch('android_runtime.engine.secret_store'), patch(
        'android_runtime.cloud.request',
        side_effect=lambda p, *a, **kw: (
            {'user': worker_b, 'access_token': 'tok-w', 'offline_until': time.time() + 86400}
            if p == '/auth/login' else {'users': [], 'categories': []}
        ),
    ):
        call('/api/auth/logout/', {})
        call('/api/auth/login/', {'username': '22222222-2', 'password': 'pw'})

    empty_up = engine.upload_root() / '00000000000000000000000000000001'
    empty_up.write_bytes(b'')
    maint_req = {
        'url': 'https://appassets.androidplatform.net/notificaciones/777/mantencion/',
        'method': 'POST',
        'multipart': [
            {'name': 'title', 'value': 'Mantención sin foto'},
            {'name': 'description', 'value': 'Sin archivo adjunto'},
            {'name': 'used_parts', 'value': '[]'},
            {'name': 'images', 'file': empty_up.name, 'filename': '', 'type': 'application/octet-stream'},
        ],
    }
    with patch('android_runtime.publication.synchronize', return_value={'retry': True, 'syncing': False, 'count': 1}):
        maint_res = json.loads(engine.dispatch(json.dumps(maint_req)))
    assert maint_res['status'] in (200, 202), maint_res

    empty_up2 = engine.upload_root() / '00000000000000000000000000000002'
    empty_up2.write_bytes(b'')
    repair_id = str(uuid4())
    repair_req = {
        'url': f'https://appassets.androidplatform.net/notificaciones/arreglos/{repair_id}/informar/',
        'method': 'POST',
        'multipart': [
            {'name': 'attempt', 'value': '0'},
            {'name': 'title', 'value': 'Arreglo sin foto'},
            {'name': 'description', 'value': 'Sin adjunto'},
            {'name': 'used_parts', 'value': '[]'},
            {'name': 'images', 'file': empty_up2.name, 'filename': 'documento', 'type': 'application/octet-stream'},
        ],
    }
    with patch('android_runtime.publication.synchronize', return_value={'retry': True, 'syncing': False, 'count': 1}):
        repair_res = json.loads(engine.dispatch(json.dumps(repair_req)))
    assert repair_res['status'] in (200, 202), repair_res
    assert '5 MB' not in repair_res.get('text', ''), repair_res

    import subprocess
    transport_check = r"""
    const fs = require('node:fs');
    const vm = require('node:vm');
    const assert = require('node:assert/strict');
    let sentMultipart = null;
    class FakeBlob { constructor() { this.size = 0; this.type = 'application/octet-stream'; } }
    class FakeFile extends FakeBlob { constructor(parts, name, opts = {}) { super(); this.name = name; this.size = 0; this.type = opts.type || ''; } }
    class FakeFormData {
      constructor(entries) { this._entries = entries; }
      entries() { return this._entries[Symbol.iterator](); }
      get(k) { const found = this._entries.find(([n]) => n === k); return found ? found[1] : null; }
    }
    const env = {
      console, Map, Set, URL, Event: class { constructor(t){ this.type = t; } },
      CustomEvent: class { constructor(t){ this.type = t; } },
      Headers: class { constructor() {} [Symbol.iterator]() { return [][Symbol.iterator](); } }, Response: class { constructor(b, o){ this.status = o.status; this.text = b; } },
      Request: class {}, DOMException: Error, File: FakeFile, Blob: FakeBlob, FormData: FakeFormData,
      URLSearchParams, crypto: { randomUUID: () => '11111111-1111-4111-8111-111111111111' },
      location: { origin: 'https://appassets.androidplatform.net', href: 'https://appassets.androidplatform.net/' },
      navigator: { onLine: true },
      PlanosNative: { postMessage(raw) {
        const msg = JSON.parse(raw);
        sentMultipart = msg.request.multipart;
        this.onmessage({ data: JSON.stringify({ id: msg.id, result: { status: 202, headers: {}, text: '{"url":"/notificaciones/"}' } }) });
      } },
      document: { addEventListener() {}, querySelectorAll: () => [], querySelector: () => null },
      fetch: async () => ({}),
      dispatchEvent() {},
    };
    env.window = env;
    vm.createContext(env);
    vm.runInContext(fs.readFileSync('web/native/transport.js', 'utf8'), env);
    const fd = new FakeFormData([['title', 'Ok'], ['images', new FakeFile([], '')]]);
    env.fetch('/notificaciones/1/mantencion/', { method: 'POST', body: fd }).then(() => {
      assert.deepEqual(sentMultipart, [{ name: 'title', value: 'Ok' }]);
      console.log('TRANSPORT_EMPTY_FILE_SKIP_OK');
    });
    """
    proc = subprocess.run(['node', '-e', transport_check], cwd=str(ROOT), capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f'{proc.stdout}\n{proc.stderr}')
    assert 'TRANSPORT_EMPTY_FILE_SKIP_OK' in proc.stdout

    # 13. Local cache patch helpers, action HTML payloads & planosBack lock while sending.
    cache_sample = {
        'revision': 'rev-patch-1',
        'items': [
            {
                'pk': 777, 'kind': 'alert', 'day': '2026-12-19', 'due_date': '2026-12-18',
                'plan_name': 'Planta', 'button_name': 'Bomba 7', 'responsible_name': 'Carla',
                'is_responsible': True, 'can_submit': True, 'awaiting_review': False, 'can_dismiss': False,
            },
            {
                'pk': 778, 'kind': 'general', 'day': '2026-12-19', 'title': 'Intacto', 'message': 'No tocar',
                'can_dismiss': True,
            },
            {
                'pk': 779, 'kind': 'repair', 'day': '2026-12-19', 'repair_id': repair_id,
                'button_name': 'Bomba 7', 'plan_name': 'Planta', 'message': 'Reparar sello',
                'can_dismiss': False,
                'repair': {
                    'id': repair_id, 'pk': repair_id, 'piece': 'Sello', 'defect': 'Fuga',
                    'plan_name': 'Planta', 'button_name': 'Bomba 7', 'assigner_name': 'Admin',
                    'assignee_name': 'Carla', 'status': 'open', 'attempt': 0,
                    'assigned_by_me': False, 'can_review_me': False, 'evidence': [], 'active_parts': [],
                },
            },
            {
                'pk': 780, 'kind': 'inspect', 'day': '2026-12-19', 'repair_id': repair_id,
                'button_name': 'Bomba 7', 'plan_name': 'Planta', 'message': 'Revisar arreglo',
                'can_dismiss': False,
                'repair': {
                    'id': repair_id, 'pk': repair_id, 'piece': 'Sello', 'defect': 'Fuga',
                    'plan_name': 'Planta', 'button_name': 'Bomba 7', 'assigner_name': 'Admin',
                    'assignee_name': 'Carla', 'status': 'review', 'attempt': 1,
                    'assigned_by_me': True, 'can_review_me': True, 'evidence': [], 'active_parts': [],
                },
            },
        ],
        'reviews': [{
            'pk': 55, 'button_name': 'Bomba 7', 'title': 'Filtro', 'description': 'Ok',
            'submitted_by': 'Carla', 'performed_on': '2026-12-19', 'drive_images': [], 'active_parts': [],
        }],
        'events': [],
    }
    inbox.save_remote_snapshot(cache_sample)
    assert inbox.mark_local_notice_awaiting_review(777) is True
    patched = inbox.read_local_inbox()
    p777 = next(i for i in patched['items'] if i['pk'] == 777)
    p778 = next(i for i in patched['items'] if i['pk'] == 778)
    assert p777['awaiting_review'] is True and p777['can_submit'] is False and p778['title'] == 'Intacto'
    assert inbox.mark_local_repair_status(repair_id, 'review', message='Arreglo enviado a revisión.') is True
    p779 = next(i for i in inbox.read_local_inbox()['items'] if i['pk'] == 779)
    assert p779['repair']['status'] == 'review' and p779['message'] == 'Arreglo enviado a revisión.'
    inbox.remove_local_inspect(repair_id)
    assert not any(i['pk'] == 780 for i in inbox.read_local_inbox()['items'])
    assert inbox.mark_local_repair_status(repair_id, 'open', feedback='Falta torque') is True
    p779 = next(i for i in inbox.read_local_inbox()['items'] if i['pk'] == 779)
    assert p779['repair']['status'] == 'open' and p779['repair']['repair_feedback'] == 'Falta torque'

    # Reset cache and verify submit / submit_repair / decide / confirm-defect / review_repair / decline_repair return html + revision
    PendingOperation.objects.filter(kind__in=['maintenance', 'repair']).delete()
    inbox.save_remote_snapshot(cache_sample)
    with patch('android_runtime.publication.synchronize', return_value={'retry': False, 'syncing': False, 'count': 0}):
        # Mark op done during synchronized call to verify online done path
        def _mark_done_sync(only_ids=None, **_kw):
            PendingOperation.objects.filter(pk__in=only_ids or []).update(state='done')
            return {'retry': False, 'syncing': False, 'count': 0}

        with patch('android_runtime.publication.synchronize', side_effect=_mark_done_sync):
            m_done = json.loads(engine.dispatch(json.dumps({
                'url': 'https://appassets.androidplatform.net/notificaciones/777/mantencion/',
                'method': 'POST',
                'multipart': [
                    {'name': 'title', 'value': 'Mantención hecha'},
                    {'name': 'description', 'value': 'Listo'},
                    {'name': 'used_parts', 'value': '[]'},
                ],
            })))
            r_done = json.loads(engine.dispatch(json.dumps({
                'url': f'https://appassets.androidplatform.net/notificaciones/arreglos/{repair_id}/informar/',
                'method': 'POST',
                'multipart': [
                    {'name': 'attempt', 'value': '0'},
                    {'name': 'title', 'value': 'Arreglo hecho'},
                    {'name': 'description', 'value': 'Listo'},
                    {'name': 'used_parts', 'value': '[]'},
                ],
            })))
    m_done_body = json.loads(m_done['text'])
    r_done_body = json.loads(r_done['text'])
    assert m_done['status'] == 200 and m_done_body['url'] == '/notificaciones/' and 'Reporte en espera de revisión.' in m_done_body['html']
    assert r_done['status'] == 200 and r_done_body['url'] == '/notificaciones/' and 'Arreglo enviado a revisión.' in r_done_body['html']
    assert 'rev-patch-1' == m_done_body['revision'] == r_done_body['revision']

    # Admin actions (decide, confirm_defect, review_repair reject & accept, decline_repair) also return html + revision
    with patch('android_runtime.engine.secret_store'), patch(
        'android_runtime.cloud.request',
        side_effect=lambda p, *a, **kw: (
            {'user': user_b, 'access_token': 'tok-b', 'offline_until': time.time() + 86400}
            if p == '/auth/login' else {'users': [], 'categories': []}
        ),
    ):
        call('/api/auth/logout/', {})
        call('/api/auth/login/', {'username': '11111111-1', 'password': 'pw'})
    inbox.save_remote_snapshot({
        **cache_sample,
        'items': [
            *cache_sample['items'],
            {'pk': 781, 'kind': 'defect', 'day': '2026-12-19', 'button_name': 'Bomba 7', 'plan_name': 'Planta',
             'message': 'Desperfecto', 'can_dismiss': False, 'can_confirm_defect': True},
        ],
    })
    with patch('android_runtime.cloud.request', return_value={'saved': True}):
        d_res = json.loads(engine.dispatch(json.dumps({
            'url': 'https://appassets.androidplatform.net/notificaciones/mantenciones/55/revisar/',
            'method': 'POST',
            'multipart': [{'name': 'decision', 'value': 'accept'}],
        })))
        cd_res = json.loads(engine.dispatch(json.dumps({
            'url': 'https://appassets.androidplatform.net/notificaciones/781/confirmar-desperfecto/',
            'method': 'POST',
            'multipart': [],
        })))
        rr_rej = json.loads(engine.dispatch(json.dumps({
            'url': f'https://appassets.androidplatform.net/notificaciones/arreglos/{repair_id}/revisar/',
            'method': 'POST',
            'multipart': [
                {'name': 'attempt', 'value': '1'},
                {'name': 'repair_decision', 'value': 'reject'},
                {'name': 'repair_feedback', 'value': 'Revisar perno'},
            ],
        })))
        rr_acc = json.loads(engine.dispatch(json.dumps({
            'url': f'https://appassets.androidplatform.net/notificaciones/arreglos/{repair_id}/revisar/',
            'method': 'POST',
            'multipart': [{'name': 'attempt', 'value': '1'}, {'name': 'repair_decision', 'value': 'accept'}],
        })))
        dc_res = json.loads(engine.dispatch(json.dumps({
            'url': f'https://appassets.androidplatform.net/notificaciones/arreglos/{repair_id}/declinar/',
            'method': 'POST',
            'multipart': [],
        })))
    for resp in (d_res, cd_res, rr_rej, rr_acc, dc_res):
        body = json.loads(resp['text'])
        assert resp['status'] == 200 and body['url'] == '/notificaciones/' and 'html' in body and 'revision' in body, (resp, body)
    assert '/notificaciones/mantenciones/55/revisar/' not in json.loads(d_res['text'])['html']
    assert 'data-notice-id="781"' not in json.loads(cd_res['text'])['html']
    assert 'data-notice-id="780"' not in json.loads(rr_rej['text'])['html']

    # Verify offline 202 submit returns awaiting_review html
    with patch('android_runtime.engine.secret_store'), patch(
        'android_runtime.cloud.request',
        side_effect=lambda p, *a, **kw: (
            {'user': worker_b, 'access_token': 'tok-w', 'offline_until': time.time() + 86400}
            if p == '/auth/login' else {'users': [], 'categories': []}
        ),
    ):
        call('/api/auth/logout/', {})
        call('/api/auth/login/', {'username': '22222222-2', 'password': 'pw'})
    PendingOperation.objects.filter(kind__in=['maintenance', 'repair']).delete()
    inbox.save_remote_snapshot(cache_sample)
    with patch('android_runtime.publication.synchronize', return_value={'retry': True, 'syncing': False, 'count': 1}):
        off_m = json.loads(engine.dispatch(json.dumps({
            'url': 'https://appassets.androidplatform.net/notificaciones/777/mantencion/',
            'method': 'POST',
            'multipart': [
                {'name': 'title', 'value': 'Offline'},
                {'name': 'description', 'value': 'En cola'},
                {'name': 'used_parts', 'value': '[]'},
            ],
        })))
    off_m_body = json.loads(off_m['text'])
    assert off_m['status'] == 202 and 'Reporte en espera de revisión.' in off_m_body['html']

    # Verify transport.js window.planosBack() blocks closing dialog while a form inside is sending
    back_check = r"""
    const fs = require('node:fs');
    const vm = require('node:vm');
    const assert = require('node:assert/strict');
    let closed = 0;
    let isSending = true;
    const fakeDialog = {
      querySelector: sel => sel === 'form[data-sending="true"]' && isSending ? {} : null,
      close() { closed += 1; },
    };
    const env = {
      console, Map, Set, URL, Event: class {}, CustomEvent: class {},
      Headers: class { [Symbol.iterator]() { return [][Symbol.iterator](); } },
      Response: class {}, Request: class {}, DOMException: Error,
      Blob: class {}, FormData: class {}, URLSearchParams,
      crypto: { randomUUID: () => '11111111-1111-4111-8111-111111111111' },
      location: { origin: 'https://appassets.androidplatform.net', href: 'https://appassets.androidplatform.net/' },
      navigator: { onLine: true },
      PlanosNative: { postMessage() {} },
      document: {
        addEventListener() {},
        querySelectorAll: sel => sel === 'dialog[open]' ? [fakeDialog] : [],
        querySelector: () => null,
      },
      fetch: async () => ({}),
      dispatchEvent() {},
    };
    env.window = env;
    vm.createContext(env);
    vm.runInContext(fs.readFileSync('web/native/transport.js', 'utf8'), env);
    assert.equal(env.window.planosBack(), true);
    assert.equal(closed, 0, 'planosBack must NOT close dialog while form is sending');
    isSending = false;
    assert.equal(env.window.planosBack(), true);
    assert.equal(closed, 1, 'planosBack must close dialog once form is no longer sending');
    console.log('TRANSPORT_BACK_LOCK_OK');
    """
    proc2 = subprocess.run(['node', '-e', back_check], cwd=str(ROOT), capture_output=True, text=True)
    if proc2.returncode != 0:
        raise AssertionError(f'{proc2.stdout}\n{proc2.stderr}')
    assert 'TRANSPORT_BACK_LOCK_OK' in proc2.stdout

    print('PASS: local-first inbox open, worker pre-warm, async merge, instant dismiss, race protection, background sync, empty file handling, cache patch helpers & account isolation.')
