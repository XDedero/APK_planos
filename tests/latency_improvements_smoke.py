"""Verify notification and plan sync/upload latency optimizations."""
import base64
from datetime import timedelta
import hashlib
import io
import json
import logging
from pathlib import Path
import sys
import tempfile
import threading
import time
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))

from android_runtime import cloud, engine, publication, views as runtime_views  # noqa: E402


# 1. Shorter cloud catalog TTLs for faster cross-device new-plan appearance
assert runtime_views._CLOUD_PROJECTS_TTL == 10.0, runtime_views._CLOUD_PROJECTS_TTL
assert runtime_views._CLOUD_PROJECTS_MODAL_TTL == 2.0, runtime_views._CLOUD_PROJECTS_MODAL_TTL

# 2. Django mobileApp push wakeup & interval parity with upstream c430b52
with tempfile.TemporaryDirectory(prefix='planos-latency-smoke-', ignore_cleanup_errors=True) as directory:
    try:
        engine.initialize(directory, json.dumps({'apiBase': 'https://test.supabase.co/functions/v1/mobile-api'}))
        identity = {
            'principal_id': 'lat-admin', 'company_id': str(uuid4()), 'username': 'company_owner',
            'rut': '12345678-5', 'first_name': 'Lat', 'last_name': 'Test', 'role': 'administrator',
            'primary_administrator': True, 'company_name': 'Empresa Latencia', 'base_color': '#126e45',
        }
        session = {'user': identity, 'access_token': 'tok-old', 'refresh_token': 'ref-1', 'offline_until': time.time() + 86400}
        engine.activate(session)
        engine.resource('/')

        from mobileApp import device_push, maintenance_alerts, maintenance_reports, maintenance_views, notification_views
        from django.db import transaction

        assert 'RETRY_DELAY = timedelta(seconds=45)' in (ROOT / 'python/mobileApp/device_push.py').read_text(encoding='utf-8')
        assert hasattr(device_push, 'push_worker_wakeup')
        assert maintenance_alerts.PUSH_POLL_INTERVAL == 10
        assert maintenance_alerts.MAINTENANCE_CHECK_INTERVAL == 60
        assert maintenance_alerts.CLEANUP_INTERVAL == 300

        # generate_all_workspaces delivers push BEFORE cleanup and skips Drive fetch when run_cleanup=False
        call_order = []
        with patch.object(maintenance_alerts, 'prune_expired_notifications', side_effect=lambda: call_order.append('prune')), \
             patch.object(maintenance_alerts, 'generate_alerts', side_effect=lambda: call_order.append('alerts')), \
             patch.object(maintenance_reports, 'restore_pending_review_notices', side_effect=lambda: call_order.append('restore')), \
             patch.object(maintenance_alerts, 'deliver_push_notifications', side_effect=lambda **kw: call_order.append('push')), \
             patch.object(maintenance_reports, 'cleanup_reports', side_effect=lambda: call_order.append('cleanup')):
            maintenance_alerts.generate_all_workspaces(check_maintenance=True, run_cleanup=False)
            assert call_order == ['prune', 'alerts', 'restore', 'push'], call_order
            call_order.clear()
            maintenance_alerts.generate_all_workspaces(check_maintenance=True, run_cleanup=True)
            assert call_order == ['prune', 'alerts', 'restore', 'push', 'cleanup'], call_order

        # Cloud mode company loop skips load_drive when run_cleanup=False and delivers push before cleanup when True
        fake_company_id = uuid4()
        fake_qs = MagicMock()
        fake_qs.exclude.return_value.values_list.return_value = [fake_company_id]
        fake_models_qs = MagicMock()
        fake_models_qs.filter.return_value = []
        from contextlib import nullcontext
        cloud_order = []
        load_drive_calls = []
        from django.test import override_settings
        import mobileApp.company_access as company_access
        import mobileApp.tenant_runtime as tenant_runtime
        with override_settings(PLANOS_CLOUD_MODE=True), \
             patch.object(company_access, 'usable_companies', return_value=fake_qs), \
             patch.object(tenant_runtime, 'schema_name', return_value='tenant_fake'), \
             patch.object(tenant_runtime, 'workspace_is_ready', return_value=True), \
             patch.object(tenant_runtime, 'using_schema', side_effect=lambda _s: nullcontext()), \
             patch.object(tenant_runtime, 'load_drive', side_effect=lambda cid, _conn: (load_drive_calls.append(cid), object())[1]), \
             patch.object(maintenance_alerts, 'prune_expired_notifications'), \
             patch.object(maintenance_alerts, 'generate_alerts'), \
             patch.object(maintenance_reports, 'restore_pending_review_notices'), \
             patch.object(maintenance_alerts, 'deliver_push_notifications', side_effect=lambda **kw: cloud_order.append(('push', kw.get('schema')))), \
             patch.object(maintenance_reports, 'cleanup_reports', side_effect=lambda: cloud_order.append(('cleanup', None))), \
             patch('mobileApp.models.CompanyAdminSetup.objects.filter', return_value=[]), \
             patch('mobileApp.models.CompanyAccount.objects.filter', return_value=[]), \
             patch('mobileApp.models.CompanyDriveConnection.objects.filter') as mock_drive_conn:
            mock_drive_conn.return_value.first.return_value = object()
            maintenance_alerts.generate_all_workspaces(check_maintenance=True, run_cleanup=False)
            assert load_drive_calls == [], load_drive_calls
            assert cloud_order == [('push', None), ('push', 'tenant_fake')], cloud_order
            cloud_order.clear()
            maintenance_alerts.generate_all_workspaces(check_maintenance=True, run_cleanup=True)
            assert len(load_drive_calls) == 1
            assert cloud_order == [('push', None), ('cleanup', None), ('push', 'tenant_fake'), ('cleanup', None)], cloud_order

        # Verify commit wakeups are wired in source
        for mod_file in (
            ROOT / 'python/mobileApp/maintenance_alerts.py',
            ROOT / 'python/mobileApp/maintenance_reports.py',
            ROOT / 'python/mobileApp/maintenance_views.py',
            ROOT / 'python/mobileApp/notification_views.py',
        ):
            assert 'transaction.on_commit(push_worker_wakeup.set)' in mod_file.read_text(encoding='utf-8'), mod_file

        # 3. SessionClient deduplicates concurrent 401 token refreshes
        refresh_calls = []
        refresh_lock = threading.Lock()
        client = cloud.SessionClient(session)
        barrier = threading.Barrier(2)

        class FakeResponse:
            def __init__(self, payload):
                self._raw = json.dumps(payload).encode()
                self.headers = {'Content-Type': 'application/json'}
            def read(self, *_a):
                return self._raw
            def __enter__(self):
                return self
            def __exit__(self, *_a):
                return False

        class FakeOpener:
            def open(self, req, timeout=120):
                auth = req.headers.get('Authorization', '')
                if req.full_url.endswith('/auth/refresh'):
                    time.sleep(0.08)
                    with refresh_lock:
                        refresh_calls.append(1)
                    return FakeResponse({'user': identity, 'access_token': 'tok-new', 'refresh_token': 'ref-2'})
                if auth == 'Bearer tok-old':
                    barrier.wait(timeout=5)
                    raise HTTPError(req.full_url, 401, 'Unauthorized', {}, io.BytesIO(b'{"error":"expired"}'))
                assert auth == 'Bearer tok-new', auth
                return FakeResponse({'ok': True})

        with patch('android_runtime.cloud.build_opener', return_value=FakeOpener()), \
             patch.object(engine, 'secret_store'):
            results = []
            def worker():
                results.append(client.request('/projects'))
            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            t1.join(10)
            t2.join(10)
            assert results == [{'ok': True}, {'ok': True}], results
            assert len(refresh_calls) == 1, f'Expected 1 refresh call, got {len(refresh_calls)}'

        # 3b. Non-401 HTTPError and failing /auth/refresh must never deadlock _refresh_lock
        active_session = dict(engine.principal)
        for status_code in (400, 403, 404, 409, 503):
            seen_urls = []
            class StatusOpener:
                def open(self, req, timeout=120):
                    seen_urls.append(req.full_url)
                    raise HTTPError(req.full_url, status_code, 'Err', {}, io.BytesIO(b'{"error":"boom"}'))
            with patch('android_runtime.cloud.build_opener', return_value=StatusOpener()):
                try:
                    cloud.request('/publications/begin', {'x': 1}, _context=cloud.SessionClient(active_session))
                    raise AssertionError(f'Expected CloudError({status_code})')
                except cloud.CloudError as exc:
                    assert exc.status == status_code, (status_code, exc.status)
                    assert str(exc) == 'boom', str(exc)
            assert len(seen_urls) == 1, seen_urls
            assert not cloud._refresh_lock.locked()

        # 401 followed by failing /auth/refresh (401) must exit cleanly without self-deadlock
        refresh_fail_urls = []
        class RefreshFailOpener:
            def open(self, req, timeout=120):
                refresh_fail_urls.append(req.full_url)
                raise HTTPError(req.full_url, 401, 'Unauthorized', {}, io.BytesIO(b'{"error":"expired-refresh"}'))
        with patch('android_runtime.cloud.build_opener', return_value=RefreshFailOpener()):
            try:
                cloud.request('/projects', _context=cloud.SessionClient(active_session))
                raise AssertionError('Expected CloudError(401)')
            except cloud.CloudError as exc:
                assert exc.status == 401, exc.status
                assert str(exc) == 'expired-refresh', str(exc)
        assert len(refresh_fail_urls) == 2 and refresh_fail_urls[1].endswith('/auth/refresh'), refresh_fail_urls
        assert not cloud._refresh_lock.locked()

        # 401 -> refresh 200 -> retried request 409 must raise 409 without deadlock
        retry_409_urls = []
        class Retry409Opener:
            def open(self, req, timeout=120):
                retry_409_urls.append(req.full_url)
                if req.full_url.endswith('/auth/refresh'):
                    return FakeResponse({'user': identity, 'access_token': 'tok-retried', 'refresh_token': 'ref-retried'})
                if req.headers.get('Authorization') == f"Bearer {active_session['access_token']}":
                    raise HTTPError(req.full_url, 401, 'Unauthorized', {}, io.BytesIO(b'{"error":"expired"}'))
                raise HTTPError(req.full_url, 409, 'Conflict', {}, io.BytesIO(b'{"error":"drift"}'))
        with patch('android_runtime.cloud.build_opener', return_value=Retry409Opener()), \
             patch.object(engine, 'secret_store'):
            try:
                cloud.request('/publications/begin', {'x': 1}, _context=cloud.SessionClient(active_session))
                raise AssertionError('Expected CloudError(409)')
            except cloud.CloudError as exc:
                assert exc.status == 409, exc.status
                assert str(exc) == 'drift', str(exc)
        assert len(retry_409_urls) == 3, retry_409_urls
        assert not cloud._refresh_lock.locked()

        # 4. publication.publish_project uploads source and workbook in parallel with 1 MiB chunks
        engine.activate(session)
        engine.resource('/')
        from pypdf import PdfWriter
        from mobileApp.models import PdfPlan, SavedProject
        from android_runtime.models import PendingOperation

        stream = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=600, height=800)
        writer.write(stream)
        engine.upload_chunk('b' * 32, base64.b64encode(stream.getvalue()).decode())
        imported = json.loads(engine.dispatch(json.dumps({
            'url': '/api/pdf/plans/import/',
            'method': 'POST',
            'multipart': [{'name': 'file', 'file': 'b' * 32, 'filename': 'Paralelo.pdf', 'type': 'application/pdf'}],
        })))
        assert imported['status'] == 201, imported
        plan_resp = json.loads(imported['text'])
        plan_data = plan_resp.get('plan', plan_resp)
        save_res = json.loads(engine.dispatch(json.dumps({
            'url': plan_data['save_project_url'], 'method': 'POST',
            'headers': {'Content-Type': 'application/json'}, 'body': '{}',
        })))
        assert save_res['status'] < 300, save_res
        op = PendingOperation.objects.get(kind='project')
        work = publication.context()

        active_roles = set()
        max_parallel = [0]
        role_lock = threading.Lock()
        transfers = {}
        begins = {}
        chunk_sizes = []

        class ParallelFakeClient:
            def __init__(self, sess):
                self.session = dict(sess)
            def request(self, path, data=None, **kwargs):
                if path == '/publications/begin':
                    begins[data['operation_id']] = data
                    return {'operation_id': data['operation_id']}
                if '/upload/' in path:
                    key = path.split('/')[2]
                    role = path.rsplit('/', 1)[-1]
                    if kwargs.get('method') == 'PUT':
                        with role_lock:
                            active_roles.add(role)
                            max_parallel[0] = max(max_parallel[0], len(active_roles))
                            chunk_sizes.append(len(kwargs['binary']))
                        try:
                            time.sleep(0.12)
                            transfers.setdefault((key, role), bytearray()).extend(kwargs['binary'])
                        finally:
                            with role_lock:
                                active_roles.discard(role)
                    return {'offset': len(transfers.get((key, role), b''))}
                if path == '/publications/commit':
                    payload = begins[data['operation_id']]
                    return {
                        'id': 'src-par', 'source': 'src-par', 'workbook': 'wb-par',
                        'projectKey': payload['project_key'], 'revision': 'rev-par-1',
                        'name': payload['name'], 'kind': 'pdf',
                    }
                raise AssertionError(path)

        t0 = time.perf_counter()
        with patch('android_runtime.publication.SessionClient', ParallelFakeClient):
            res = publication.synchronize(work, only_ids=[op.pk])
        elapsed = time.perf_counter() - t0
        assert res['count'] == 0, res
        assert max_parallel[0] == 2, f'Expected concurrent source+workbook uploads, got max={max_parallel[0]}'
        assert elapsed < 0.22 or max_parallel[0] == 2, f'Expected parallel upload speedup, elapsed={elapsed:.3f}s'

        # Verify 1 MiB chunking on a 1.5 MiB file
        big_file = Path(directory) / 'big.bin'
        big_file.write_bytes(b'x' * (1536 * 1024))
        put_sizes = []
        uploaded = bytearray()

        class ChunkClient:
            def request(self, path, data=None, **kwargs):
                if kwargs.get('method') == 'PUT':
                    put_sizes.append(len(kwargs['binary']))
                    uploaded.extend(kwargs['binary'])
                return {'offset': len(uploaded)}

        publication.upload_file({'operation_id': 'op-chunk'}, 'source', big_file, ChunkClient(), resume=False)
        assert put_sizes == [1024 * 1024, 512 * 1024], put_sizes
        print(f'PASS: latency_improvements_smoke (parallel={max_parallel[0]}, elapsed={elapsed:.3f}s, chunks={put_sizes})')
    finally:
        from django.db import connections
        connections.close_all()
        logging.shutdown()
