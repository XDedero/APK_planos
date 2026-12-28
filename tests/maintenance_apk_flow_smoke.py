"""Verify APK maintenance inbox rendering, submission (online/conflict/offline), and admin review."""
import contextlib
import json
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
from android_runtime import engine  # noqa: E402


with tempfile.TemporaryDirectory(prefix='planos-maint-apk-', ignore_cleanup_errors=True) as directory, contextlib.ExitStack() as cleanup:
    engine.initialize(directory, json.dumps({'apiBase': 'https://test.supabase.co/functions/v1/mobile-api'}))
    from android_runtime import inbox, publication
    from android_runtime.models import PendingOperation
    from django.db import connections
    cleanup.callback(connections.close_all)

    company_id = str(uuid4())
    worker = {
        'principal_id': 'worker-11', 'company_id': company_id, 'username': 'worker_11',
        'rut': '22222222-2', 'first_name': 'Vicente', 'last_name': 'Sepúlveda', 'role': 'worker',
        'primary_administrator': False, 'company_name': 'Empresa Prueba', 'base_color': '#0b5c4d',
    }
    admin = {
        'principal_id': 'admin-1', 'company_id': company_id, 'username': 'company_owner',
        'rut': '11111111-1', 'first_name': 'Ana', 'last_name': 'Jefa', 'role': 'administrator',
        'primary_administrator': True, 'company_name': 'Empresa Prueba', 'base_color': '#0b5c4d',
    }

    def call(url, *, body=None, multipart=None):
        req = {
            'url': url,
            'method': 'POST' if (body is not None or multipart is not None) else 'GET',
            'headers': {'Content-Type': 'application/json'},
        }
        if body is not None:
            req['body'] = json.dumps(body)
        if multipart is not None:
            req['multipart'] = multipart
        res = json.loads(engine.dispatch(json.dumps(req)))
        ctype = res['headers'].get('Content-Type', '')
        data = json.loads(res['text']) if 'application/json' in ctype else res['text']
        return res['status'], data

    def login_as(identity):
        with patch('android_runtime.engine.secret_store'), patch(
            'android_runtime.cloud.request',
            side_effect=lambda p, *a, **kw: (
                {'user': identity, 'access_token': 'tok-' + identity['principal_id'], 'offline_until': time.time() + 86400}
                if p == '/auth/login' else {'users': [], 'categories': []}
            ),
        ):
            call('/')
            st, _ = call('/api/auth/login/', body={'username': identity['rut'], 'password': 'pw'})
            assert st == 200

    # --- 1. Worker sees submit form when remote responsible_id=11 != local request.user.pk=1 ---
    login_as(worker)
    worker_snap = {
        'revision': 'w-rev-1',
        'reviews': [],
        'items': [
            {
                'pk': 688,
                'kind': 'reminder',
                'day': '2026-12-23',
                'last_maintenance': '2026-11-23',
                'due_date': '2026-12-23',
                'plan_name': 'Plano Bombas.pdf',
                'button_name': 'Jthttg54',
                'category_name': 'BOMBA',
                'responsible_id': 11,  # Remote Postgres auth_user.id != local SQLite pk=1
                'responsible_name': 'Vicente Sepúlveda',
                'is_responsible': True,
                'can_submit': True,
                'button_deleted': False,
                'can_dismiss': False,
            },
            {
                'pk': 689,
                'kind': 'alert',
                'day': '2026-12-23',
                'last_maintenance': '2026-11-23',
                'due_date': '2026-12-23',
                'plan_name': 'Plano Motores.pdf',
                'button_name': 'SinFlag',
                'responsible_id': 11,
                'responsible_name': 'Vicente Sepúlveda',
                'can_submit': True,  # Legacy cached snapshot without is_responsible
                'button_deleted': False,
                'can_dismiss': False,
            },
            {
                'pk': 690,
                'kind': 'alert',
                'day': '2026-12-23',
                'last_maintenance': '2026-11-23',
                'due_date': '2026-12-23',
                'plan_name': 'Plano Ajeno.pdf',
                'button_name': 'Ajeno',
                'responsible_id': 1,  # Collides with local pk=1, but is_responsible is False!
                'responsible_name': 'Otro Usuario',
                'is_responsible': False,
                'can_submit': False,
                'button_deleted': False,
                'can_dismiss': False,
            },
        ],
        'events': [],
    }
    inbox.save_remote_snapshot(worker_snap)
    st, html = call('/notificaciones/?partial=1')
    assert st == 200
    assert html.count('Informar mantención realizada') == 2, html
    assert '/notificaciones/688/mantencion/' in html
    assert '/notificaciones/689/mantencion/' in html
    assert '/notificaciones/690/mantencion/' not in html

    # --- 2. Online submit sends immediately and returns 200 ---
    cloud_calls = []
    class OnlineClient:
        def __init__(self, sess):
            self.session = sess
        def request(self, path, data=None, **_kw):
            cloud_calls.append((path, data))
            if path.startswith('/inbox/submit/'):
                assert data['used_parts'] == [{'spare_part_id': 5, 'quantity': 2}], data
                return {'committed': False}
            if path.startswith('/inbox/confirm/'):
                return {'committed': True}
            raise AssertionError(path)

    with patch('android_runtime.publication.SessionClient', OnlineClient):
        st, data = call('/notificaciones/688/mantencion/', multipart=[
            {'name': 'title', 'value': 'Cambio de sello'},
            {'name': 'description', 'value': 'Todo ok'},
            {'name': 'used_parts', 'value': json.dumps([{'spare_part_id': 5, 'quantity': 2}])},
        ])
    assert st == 200, (st, data)
    assert data['url'] == '/notificaciones/'
    assert [p.split('/')[2] for p, _ in cloud_calls] == ['submit', 'confirm'], cloud_calls
    assert PendingOperation.objects.filter(kind='maintenance', state='done').count() == 1

    # --- 3. Conflict submit returns 409 with real server error and cleans up op ---
    from android_runtime.cloud import CloudError
    class ConflictClient:
        def __init__(self, sess):
            self.session = sess
        def request(self, path, data=None, **_kw):
            raise CloudError('Stock insuficiente para prueba', 409)

    with patch('android_runtime.publication.SessionClient', ConflictClient):
        st, data = call('/notificaciones/689/mantencion/', multipart=[
            {'name': 'title', 'value': 'Revisión fallida'},
            {'name': 'description', 'value': ''},
            {'name': 'used_parts', 'value': '[]'},
        ])
    assert st == 409 and 'Stock insuficiente' in data['error'], (st, data)
    assert not PendingOperation.objects.filter(entity='notice:689').exists()

    # --- 4. Offline submit queues (202) and shows 'Reporte en espera de revisión.' ---
    class OfflineClient:
        def __init__(self, sess):
            self.session = sess
        def request(self, *_a, **_kw):
            raise CloudError('Sin conexión', 503)

    with patch('android_runtime.publication.SessionClient', OfflineClient), \
         patch('android_runtime.publication.schedule'):
        st, data = call('/notificaciones/689/mantencion/', multipart=[
            {'name': 'title', 'value': 'Guardado offline'},
            {'name': 'description', 'value': 'Sin señal'},
            {'name': 'used_parts', 'value': '[]'},
        ])
    assert st == 202, (st, data)
    assert PendingOperation.objects.filter(entity='notice:689', state='pending').exists()
    st, html_after_offline = call('/notificaciones/?partial=1')
    assert st == 200 and 'Reporte en espera de revisión.' in html_after_offline, html_after_offline

    # --- 5. Admin supervisor sees review card and accept/reject works cleanly ---
    login_as(admin)
    admin_snap = {
        'revision': 'a-rev-1',
        'items': [],
        'reviews': [
            {
                'pk': 42,
                'title': 'listo',
                'description': 'si',
                'responsible_name': 'vicente sepulveda',
                'button_name': 'Jthttg54',
                'plan_name': 'Plano Bombas.pdf',
                'created_at': '2026-12-23T12:00:00+00:00',
                'drive_images': [],
                'active_parts': [{'name': 'prueba', 'quantity': 20, 'category_name': 'BOMBA', 'is_mandatory': False}],
            },
            {
                'pk': 43,
                'title': 'otra',
                'description': 'falta foto',
                'responsible_name': 'vicente sepulveda',
                'button_name': 'Jthttg55',
                'plan_name': 'Plano Bombas.pdf',
                'created_at': '2026-12-23T12:05:00+00:00',
                'drive_images': [],
                'active_parts': [],
            },
        ],
        'events': [],
    }
    inbox.save_remote_snapshot(admin_snap)
    st, admin_html = call('/notificaciones/?partial=1')
    assert st == 200
    assert 'Aceptar mantención' in admin_html and 'Rechazar y volver a avisar' in admin_html
    assert '/notificaciones/mantenciones/42/revisar/' in admin_html

    decide_calls = []
    def mock_cloud(path, payload=None, **_kw):
        decide_calls.append((path, payload))
        return {'saved': True}

    with patch('android_runtime.cloud.request', side_effect=mock_cloud):
        st1, res1 = call('/notificaciones/mantenciones/42/revisar/', multipart=[{'name': 'decision', 'value': 'accept'}])
        st2, res2 = call('/notificaciones/mantenciones/43/revisar/', multipart=[{'name': 'decision', 'value': 'reject'}])
    assert st1 == 200 and res1['url'] == '/notificaciones/', (st1, res1)
    assert st2 == 200 and res2['url'] == '/notificaciones/', (st2, res2)
    assert decide_calls == [
        ('/inbox/decide/42', {'decision': 'accept', 'message': None}),
        ('/inbox/decide/43', {'decision': 'reject', 'message': None}),
    ], decide_calls
    st, admin_html_after = call('/notificaciones/?partial=1')
    assert st == 200 and '/notificaciones/mantenciones/42/revisar/' not in admin_html_after
    assert '/notificaciones/mantenciones/43/revisar/' not in admin_html_after

    # --- 6. prepared_images accepts BMP, GIF, RGBA PNG, large >5MB image, and rejects >25MB/empty/corrupt ---
    import io
    from django.core.exceptions import ValidationError
    from django.core.files.uploadedfile import SimpleUploadedFile
    from PIL import Image
    from mobileApp.maintenance_storage import MAX_IMAGE_BYTES, MAX_UPLOAD_IMAGE_BYTES, prepared_images

    for fmt, mode, name in [('BMP', 'RGB', 'a.bmp'), ('GIF', 'P', 'b.gif'), ('PNG', 'RGBA', 'c.png')]:
        buf = io.BytesIO()
        img = Image.new(mode, (120, 90), (20, 120, 200, 128) if mode == 'RGBA' else 10)
        img.save(buf, format=fmt)
        out = prepared_images([SimpleUploadedFile(name, buf.getvalue())])
        assert len(out) == 1 and out[0][:2] == b'\xff\xd8' and len(out[0]) <= MAX_IMAGE_BYTES, (fmt, len(out[0]))

    # Uncompressed BMP > 5 MB raw (and < 25 MB) shrinks cleanly to JPEG <= 5 MB
    big_buf = io.BytesIO()
    Image.new('RGB', (1600, 1200), (40, 80, 160)).save(big_buf, format='BMP')
    big_bytes = big_buf.getvalue()
    assert len(big_bytes) > MAX_IMAGE_BYTES and len(big_bytes) <= MAX_UPLOAD_IMAGE_BYTES
    big_out = prepared_images([SimpleUploadedFile('big.bmp', big_bytes)])
    assert len(big_out) == 1 and big_out[0][:2] == b'\xff\xd8' and len(big_out[0]) <= MAX_IMAGE_BYTES

    for bad_name, bad_bytes in [('empty.jpg', b''), ('corrupt.jpg', b'not-an-image'), ('huge.jpg', b'x' * (MAX_UPLOAD_IMAGE_BYTES + 1))]:
        try:
            prepared_images([SimpleUploadedFile(bad_name, bad_bytes)])
            raise AssertionError(f'{bad_name} should have failed validation')
        except ValidationError:
            pass

    print('PASS: maintenance_apk_flow_smoke (worker form, legacy fallback, non-responsible hidden, online/conflict/offline submit, admin accept/reject, multi-format images)')
