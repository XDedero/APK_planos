"""Regression checks for APK button visibility from PWA and button publication from APK."""
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from openpyxl import Workbook
from pypdf import PdfWriter

ROOT = Path(__file__).resolve().parents[1]
PWA_SCRIPTS = ROOT.parent / 'proyectomobile' / 'scripts'
sys.path.insert(0, str(ROOT / 'python'))

from django.core.files.uploadedfile import SimpleUploadedFile

DATA_DIR = TemporaryDirectory(prefix='apk-btn-sync-')
try:
    os.environ.update({
        'DJANGO_SETTINGS_MODULE': 'android_runtime.settings',
        'PLANOS_ANDROID_DATA': DATA_DIR.name,
        'PLANOS_ANDROID_SECRET': 'regression-secret-key-98765',
    })
    import django
    django.setup()

    from android_runtime import engine, publication
    from android_runtime.models import PendingOperation
    from mobileApp.models import ButtonCategory

    config = json.loads((ROOT / 'web/app-config.json').read_text(encoding='utf-8'))
    config['automaticSync'] = False
    engine.initialize(DATA_DIR.name, json.dumps(config))

    session = {
        'user': {
            'company_id': '11111111-1111-4111-8111-111111111111',
            'company_name': 'Empresa Test',
            'principal_id': 'owner:1',
            'username': 'company_owner',
            'first_name': 'Owner',
            'last_name': 'Test',
            'rut': '11111111-1',
            'role': 'administrator',
            'primary_administrator': True,
            'base_color': '#0f5c4d',
            'brand_revision': 1,
            'logo_base64': '',
        },
        'access_token': 'a' * 64,
        'refresh_token': 'b' * 64,
        'offline_until': 2_999_999_999,
    }
    engine.activate(session)
    engine.resource('/')

    pdf_buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=600, height=800)
    writer.write(pdf_buf)
    pdf_bytes = pdf_buf.getvalue()

    wb_buf = io.BytesIO()
    wb = Workbook()
    ws = wb.active
    ws.title = 'Hoja 1'
    ws['A1'] = 'Motor Test'
    wb.save(wb_buf)
    raw_wb_bytes = wb_buf.getvalue()

    sector_id = str(uuid4())
    cat_id = str(uuid4())
    cloud_key = 'project_regression_sync'
    pdf_drive_id = 'drv_pdf_reg_1'
    xlsx_drive_id = 'drv_xlsx_reg_1'

    stale_manifest = {
        'format': 'motor-plan-project',
        'version': 3,
        'kind': 'pdf',
        'name': 'Plano Sincronizado',
        'auto_save': True,
        'display_settings': {},
        'sectors': [{'id': sector_id, 'name': 'Sector A', 'shape': 'rectangle', 'color': '#22c55e', 'page': 1, 'x': 200, 'y': 200, 'width': 200, 'height': 200, 'rotation': 0}],
        'owner_username': 'company_owner',
        'source': 'plan/source.pdf',
        'markers': [],
        'workbook': 'w1',
        'workbook_mode': 'imported',
        'listing': None,
        'listing_name': 'Plano.xlsx',
        'sheets': [{'name': 'Hoja 1', 'is_listing': False, 'is_primary': False, 'is_protected': False, 'listing_order': 0, 'origin_uuid': None}],
        'workbooks': [{'key': 'w1', 'name': 'Plano.xlsx', 'path': 'workbooks/w1.xlsx', 'origin_uuid': None}],
    }
    with TemporaryDirectory(prefix='attach-') as tmp:
        wb_file = Path(tmp) / 'book.xlsx'
        pdf_file = Path(tmp) / 'source.pdf'
        wb_file.write_bytes(raw_wb_bytes)
        pdf_file.write_bytes(pdf_bytes)
        from android_runtime.portable import attach_manifest
        attach_manifest(wb_file, stale_manifest, pdf_file, cloud_key)
        embedded_wb_bytes = wb_file.read_bytes()

    state = {
        'revision': 'pair-rev-1',
        'metadata_revision': 'meta-hash-1',
        'metadata': {
            'name': 'Plano Sincronizado',
            'display_settings': {},
            'plan_mode': 'imported',
            'auto_save': True,
            'sectors': stale_manifest['sectors'],
            'sheets': stale_manifest['sheets'],
            'source': 'tenant',
            'markers': [
                {
                    'page': 1, 'x': 0.25, 'y': 0.25, 'label': 'Motor PWA',
                    'sheet': 'Hoja 1', 'button_color': '#16a34a',
                    'category_id': cat_id, 'category_name': 'Motores',
                    'sector_id': sector_id,
                    'show_description': True,
                    'descriptions': [{'key': 'Potencia', 'value': '10 HP'}],
                    'maintenance': {'last_date': '2026-10-01', 'interval': 3, 'unit': 'months'},
                },
                {
                    'page': 1, 'x': 0.55, 'y': 0.55, 'label': 'Motor Nueva Hoja Pendiente',
                    'sheet': 'Hoja Nueva No Subida', 'button_color': 'invalid-color',
                    'show_description': False,
                },
            ],
        },
    }

    def mock_remote(path, data=None, *, method=None, output=None, **_kwargs):
        base = path.split('?', 1)[0]
        if base == f'/files/{pdf_drive_id}':
            Path(output).write_bytes(pdf_bytes)
            return {'size': len(pdf_bytes)}
        if base == f'/files/{xlsx_drive_id}':
            Path(output).write_bytes(embedded_wb_bytes)
            return {'size': len(embedded_wb_bytes)}
        if base == f'/projects/{pdf_drive_id}':
            return {
                'id': pdf_drive_id,
                'projectKey': cloud_key,
                'kind': 'pdf',
                'name': 'Plano Sincronizado',
                'source': pdf_drive_id,
                'workbook': xlsx_drive_id,
                'owner_username': 'company_owner',
                'owner_name': 'Owner Test',
                'auto_save': True,
                'revision': state['revision'],
                'legacy_revision': state['revision'],
                'metadata_revision': state['metadata_revision'],
                'can_edit': True,
                'edit_level': 'full',
                'edit_sector_id': '',
            }
        if base == f'/projects/{pdf_drive_id}/metadata':
            return state['metadata']
        if base == '/auth/session':
            return {'user': session['user']}
        raise AssertionError(f'Unexpected remote path: {path}')

    # 1. Opening project from APK overlays /projects/<id>/metadata onto stale Drive manifest
    with patch('android_runtime.cloud.request', side_effect=mock_remote):
        res = json.loads(engine.dispatch(json.dumps({
            'url': f'/api/projects/cloud/{pdf_drive_id}/open/',
            'method': 'POST',
            'headers': {'Content-Type': 'application/json'},
            'body': '{}',
        })))
    assert res['status'] == 200, res
    opened_plan = json.loads(res['text'])['plan']
    assert len(opened_plan['markers']) == 2, f"Expected 2 markers from metadata, got {opened_plan['markers']}"
    assert opened_plan['markers'][0]['label'] == 'Motor PWA'
    assert opened_plan['markers'][0]['sheet_name'] == 'Hoja 1'
    assert opened_plan['markers'][1]['label'] == 'Motor Nueva Hoja Pendiente'
    assert opened_plan['markers'][1]['sheet_name'] == ''
    print('[OK] 1. open_project overlaid live metadata markers even when Drive XLSX manifest had 0 buttons')

    # 2. Same Drive revision + new metadata_revision must flag remote update & reload markers
    state['metadata_revision'] = 'meta-hash-2'
    state['metadata']['markers'].append({
        'page': 1, 'x': 0.75, 'y': 0.75, 'label': 'Motor PWA 3',
        'sheet': '', 'button_color': '#dc2626',
    })
    with patch('android_runtime.cloud.request', side_effect=mock_remote):
        ver = json.loads(engine.dispatch(json.dumps({
            'url': f"/api/projects/pdf/{opened_plan['id']}/version/?live=1",
            'method': 'GET',
        })))
        assert ver['status'] == 200, ver
        ver_data = json.loads(ver['text'])
        assert ver_data['remote'] is True and ver_data['stale'] is True, ver_data

        ref = json.loads(engine.dispatch(json.dumps({
            'url': f"/api/projects/pdf/{opened_plan['id']}/refresh/",
            'method': 'POST',
            'headers': {'Content-Type': 'application/json'},
            'body': '{}',
        })))
        assert ref['status'] == 200, ref
        ref_plan = json.loads(ref['text'])['plan']
        assert len(ref_plan['markers']) == 3, ref_plan['markers']
        assert ref_plan['markers'][2]['label'] == 'Motor PWA 3'
    print('[OK] 2. metadata_revision drift invalidates local cache in project_version and refresh_project')

    # 3. Adding a button in APK includes it immediately in API & published manifest
    cat = ButtonCategory.objects.filter(name='Motores').first() or ButtonCategory.objects.first()
    if cat is None:
        cat = ButtonCategory.objects.create(name='Motores Reg')
    create_res = json.loads(engine.dispatch(json.dumps({
        'url': ref_plan['markers_url'],
        'method': 'POST',
        'headers': {'Content-Type': 'application/json'},
        'body': json.dumps({
            'page': 1, 'x': 0.85, 'y': 0.25, 'label': 'Boton APK Nuevo',
            'origin': 'blank', 'category_id': str(cat.pk),
            'maintenance': {'last_date': '2026-10-01', 'interval': 3, 'unit': 'months'},
        }),
    })))
    assert create_res['status'] == 201, create_res
    created_marker = json.loads(create_res['text'])['marker']
    assert created_marker['label'] == 'Boton APK Nuevo'

    captured_begin = {}
    committed = {'done': False}

    class FakeClient:
        def __init__(self, sess):
            self.session = sess

        def request(self, path, data=None, **kwargs):
            if path == '/publications/begin':
                captured_begin.update(data)
                return {'operation_id': data['operation_id']}
            if '/upload/' in path:
                return {'offset': len(kwargs.get('binary', b''))}
            if path == '/publications/commit':
                committed['done'] = True
                return {
                    'id': pdf_drive_id, 'projectKey': cloud_key, 'revision': 'pair-rev-2',
                    'name': 'Plano Sincronizado', 'kind': 'pdf',
                    'source': pdf_drive_id, 'workbook': xlsx_drive_id,
                    'owner_username': 'company_owner', 'files': {'source': {'id': pdf_drive_id}, 'workbook': {'id': xlsx_drive_id}},
                }
            raise AssertionError(f'Unexpected publication path: {path}')

    op = PendingOperation.objects.filter(entity=cloud_key).order_by('-created_at').first()
    if op is None:
        save_res = json.loads(engine.dispatch(json.dumps({
            'url': ref_plan['save_project_url'],
            'method': 'POST',
            'headers': {'Content-Type': 'application/json'},
            'body': '{}',
        })))
        assert save_res['status'] == 200, save_res
        op = PendingOperation.objects.filter(entity=cloud_key).order_by('-created_at').first()
    assert op is not None
    with patch('android_runtime.publication.SessionClient', FakeClient):
        work = publication.context()
        res_sync = publication.synchronize(work, only_ids=[op.pk])
    assert committed['done'] is True, res_sync
    labels = [m.get('label') for m in captured_begin['manifest']['markers']]
    assert 'Boton APK Nuevo' in labels and len(labels) == 4, labels
    print('[OK] 3. APK created button and published all 4 markers in manifest cleanly')

    # 4. Immediate live create & delete queueing, in-flight retry protection, and conflict discard
    live_res = json.loads(engine.dispatch(json.dumps({
        'url': ref_plan['markers_url'],
        'method': 'POST',
        'headers': {
            'Content-Type': 'application/json',
            'X-Live-Plan': f'pdf/{cloud_key}',
            'X-Live-Token': str(uuid4()),
        },
        'body': json.dumps({
            'page': 1, 'x': 0.35, 'y': 0.65, 'label': 'Boton Live Rapido',
            'origin': 'blank', 'category_id': str(cat.pk),
            'maintenance': {'last_date': '2026-10-01', 'interval': 3, 'unit': 'months'},
        }),
    })))
    assert live_res['status'] == 201, live_res
    live_marker = json.loads(live_res['text'])['marker']
    import time
    for _ in range(30):
        if PendingOperation.objects.filter(entity=cloud_key, state='pending').exists():
            break
        time.sleep(0.05)
    op_live1 = PendingOperation.objects.filter(entity=cloud_key, state='pending').order_by('-created_at').first()
    assert op_live1 is not None, 'X-Live-Plan create_marker should enqueue PendingOperation within ~50ms'

    # Deleting that button immediately queues/updates the pending operation; also ensure an
    # already-started (attempts > 0) op is NOT coalesced into a later pending op.
    PendingOperation.objects.filter(pk=op_live1.pk).update(attempts=1)
    del_res = json.loads(engine.dispatch(json.dumps({
        'url': live_marker['delete_url'],
        'method': 'POST',
        'headers': {
            'Content-Type': 'application/json',
            'X-Live-Plan': f'pdf/{cloud_key}',
            'X-Live-Token': str(uuid4()),
        },
        'body': '{}',
    })))
    assert del_res['status'] == 200, del_res
    for _ in range(30):
        if PendingOperation.objects.filter(entity=cloud_key, state='pending', attempts=0).exists():
            break
        time.sleep(0.05)
    op_live2 = PendingOperation.objects.filter(entity=cloud_key, state='pending', attempts=0).order_by('-created_at').first()
    assert op_live2 is not None and op_live2.pk != op_live1.pk

    order = []
    class OrderFakeClient:
        def __init__(self, sess):
            self.session = sess
        def request(self, path, data=None, **kwargs):
            if path == '/publications/begin':
                order.append(('begin', data['operation_id'], data['base_revision']))
                return {'operation_id': data['operation_id']}
            if '/upload/' in path:
                return {'offset': len(kwargs.get('binary', b''))}
            if path == '/publications/commit':
                op_id = data['operation_id']
                order.append(('commit', op_id))
                return {
                    'id': pdf_drive_id, 'projectKey': cloud_key, 'revision': f'rev-{op_id[:6]}',
                    'name': 'Plano Sincronizado', 'kind': 'pdf',
                    'source': pdf_drive_id, 'workbook': xlsx_drive_id,
                    'owner_username': 'company_owner', 'files': {'source': {'id': pdf_drive_id}, 'workbook': {'id': xlsx_drive_id}},
                }
            raise AssertionError(path)

    with patch('android_runtime.publication.SessionClient', OrderFakeClient):
        publication.synchronize(publication.context())
    assert [x[1] for x in order if x[0] == 'commit'] == [str(op_live1.pk), str(op_live2.pk)], order
    assert order[2] == ('begin', str(op_live2.pk), f'rev-{str(op_live1.pk)[:6]}')
    print('[OK] 4. Immediate live create/delete queueing and non-coalescing of attempts>0 ops verified')

    # Conflict recovery: discarding a conflicted op clears unsynced blocker & resets remote ref
    conflict_op = PendingOperation.objects.create(
        entity=cloud_key, kind='project', state='conflict', error='Conflicto simulado',
        payload={'plan_id': ref_plan['id'], 'saved_id': 1, 'name': 'Plano Sincronizado', 'kind': 'pdf'},
    )
    discard_res = json.loads(engine.dispatch(json.dumps({
        'url': f'/api/native/operations/{conflict_op.pk}/discard/',
        'method': 'POST',
        'headers': {'Content-Type': 'application/json'},
        'body': '{}',
    })))
    assert discard_res['status'] == 200, discard_res
    assert not PendingOperation.objects.filter(pk=conflict_op.pk).exists()
    from android_runtime.views import _has_unsynced_project_changes
    from mobileApp.models import PdfPlan
    assert not _has_unsynced_project_changes(PdfPlan.objects.get(pk=ref_plan['id']))

    # download_project_files must NOT cache stale manifest if /metadata fails
    from android_runtime.sync import download_project_files
    from android_runtime.cloud import CloudError
    def failing_meta_remote(path, **_kwargs):
        base = path.split('?', 1)[0]
        if base == f'/files/{pdf_drive_id}':
            Path(_kwargs['output']).write_bytes(pdf_bytes)
            return {}
        if base == f'/files/{xlsx_drive_id}':
            Path(_kwargs['output']).write_bytes(embedded_wb_bytes)
            return {}
        if base == f'/projects/{pdf_drive_id}/metadata':
            raise CloudError('Temporal 503', 503)
        raise AssertionError(path)
    with TemporaryDirectory(prefix='dl-fail-') as tmpdl:
        raised = False
        try:
            download_project_files({
                'id': pdf_drive_id, 'projectKey': cloud_key, 'source': pdf_drive_id,
                'workbook': xlsx_drive_id, 'metadata_revision': 'meta-hash-x', 'name': 'Plano.pdf',
            }, tmpdl, client=failing_meta_remote)
        except CloudError:
            raised = True
        assert raised, 'download_project_files must raise when metadata_revision requires /metadata'
    print('[OK] 5. Conflict discard recovery and strict metadata fetch verification passed')

    # 6. Defensive colorMarker JS check
    js_test = r"""
    const fs = require('node:fs');
    const code = fs.readFileSync(process.argv[1], 'utf8');
    const window = {};
    const fn = new Function('window', 'document', 'ResizeObserver', 'AbortController', code + '; return PdfPlanViewer;');
    const Viewer = fn(window, {}, class{observe(){}}, class{constructor(){this.signal={}}abort(){}});
    const proto = Viewer.prototype;
    const pin = { style: {} };
    proto.colorMarker(pin, '');
    proto.colorMarker(pin, null);
    proto.colorMarker(pin, 'rgb(1,2,3)');
    if (!pin.style.backgroundColor) throw new Error('missing fallback backgroundColor');
    proto.colorMarker(pin, '#16a34a');
    if (pin.style.backgroundColor !== '#16a34a') throw new Error('valid hex color not applied');
    """
    subprocess.run(
        ['node', '-e', js_test, str(ROOT / 'android/app/src/main/assets/static/mobileApp/pdf-viewer.js')],
        check=True,
    )
    print('[OK] 6. pdf-viewer.js colorMarker safely handles empty, null, and non-hex colors')

    # 7. KeepAliveHTTPSHandler socket timeout propagation, idle eviction, and stale socket retry
    import email.message
    import http.client
    import socket
    import time as _time
    import urllib.request
    from android_runtime.cloud import KeepAliveHTTPSHandler

    handler = KeepAliveHTTPSHandler()
    s1, s2 = socket.socketpair()
    s_exp1, s_exp2 = socket.socketpair()
    s_retry1, s_retry2 = socket.socketpair()
    try:
        s1.settimeout(6.0)
        pooled_conn = http.client.HTTPSConnection('cloud.example.com', timeout=6)
        pooled_conn.sock = s1
        handler._release('cloud.example.com', pooled_conn)
        borrowed, reused = handler._borrow('cloud.example.com', 120)
        assert reused is True and borrowed is pooled_conn
        assert borrowed.timeout == 120
        assert borrowed.sock.gettimeout() is not None and abs(borrowed.sock.gettimeout() - 120.0) < 0.05

        expired_conn = http.client.HTTPSConnection('expired.example.com', timeout=6)
        expired_conn.sock = s_exp1
        exp_key = ('expired.example.com', id(handler._context))
        with handler._lock:
            handler._pool[exp_key] = [(_time.monotonic() - handler._IDLE_TTL - 1.0, expired_conn)]
        fresh_after_exp, reused_after_exp = handler._borrow('expired.example.com', 30)
        assert reused_after_exp is False and fresh_after_exp is not expired_conn
        assert s_exp1.fileno() == -1
        fresh_after_exp.close()

        for exc_factory in (
            lambda: http.client.RemoteDisconnected('Remote end closed connection without response'),
            lambda: BrokenPipeError(32, 'Broken pipe'),
        ):
            retry_handler = KeepAliveHTTPSHandler()
            stale_conn = http.client.HTTPSConnection('retry.example.com', timeout=8)
            s_tmp, s_peer = socket.socketpair()
            try:
                s_tmp.settimeout(8.0)
                stale_conn.sock = s_tmp
                calls = []

                def stale_request(*args, **kwargs):
                    calls.append(('stale', args[0]))
                    raise exc_factory()

                stale_conn.request = stale_request
                retry_handler._release('retry.example.com', stale_conn)

                class FreshConn:
                    def __init__(self, host, timeout=None, context=None):
                        self.host = host
                        self.timeout = timeout
                        self.sock = None

                    def request(self, method, url, body=None, headers=None, encode_chunked=False):
                        calls.append(('fresh', method))

                    def getresponse(self):
                        class _Resp:
                            status = 200
                            reason = 'OK'
                            version = 11
                            headers = email.message.Message()
                            msg = headers
                            will_close = True
                            fp = None

                            def isclosed(self):
                                return True

                            def read(self, amt=None):
                                return b'{"ok":true}'

                            def close(self):
                                pass

                        return _Resp()

                    def close(self):
                        pass

                req = urllib.request.Request(
                    'https://retry.example.com/publications/begin',
                    data=b'{"operation_id":"op-1"}',
                    headers={'Content-Type': 'application/json'},
                    method='POST',
                )
                req.timeout = 120
                with patch('android_runtime.cloud.http.client.HTTPSConnection', FreshConn):
                    resp = retry_handler.https_open(req)
                    assert resp.status == 200 and resp.read() == b'{"ok":true}'
                assert calls == [('stale', 'POST'), ('fresh', 'POST')], calls
                stale_conn.sock = None
            finally:
                for sock in (s_tmp, s_peer):
                    try:
                        sock.close()
                    except OSError:
                        pass
    finally:
        with handler._lock:
            for pool_key in list(handler._pool.keys()):
                if pool_key[0] in {'cloud.example.com', 'expired.example.com', 'retry.example.com'}:
                    handler._pool.pop(pool_key, None)
        for sock in (s1, s2, s_exp1, s_exp2, s_retry1, s_retry2):
            try:
                sock.close()
            except OSError:
                pass
    print('[OK] 7. KeepAliveHTTPSHandler propagates borrow timeout, evicts expired sockets, and retries stale connections')

    # 8. Adding buttons with Excel (.xlsx single/multi-sheet, .xls, direct multipart) & >512 KB chunked publication
    from django.conf import settings as django_settings
    from django.test import Client
    from mobileApp.models import SavedProject

    allowed_host = next((h for h in getattr(django_settings, 'ALLOWED_HOSTS', []) if h and h != '*'), '127.0.0.1')
    django_client = Client(HTTP_HOST=allowed_host)

    def make_xlsx_bytes(sheet_specs):
        book = Workbook()
        first = True
        for sheet_title, rows in sheet_specs:
            sheet = book.active if first else book.create_sheet(sheet_title)
            if first:
                sheet.title = sheet_title
                first = False
            for r_idx, row_vals in enumerate(rows, start=1):
                for c_idx, val in enumerate(row_vals, start=1):
                    sheet.cell(row=r_idx, column=c_idx, value=val)
        buf = io.BytesIO()
        book.save(buf)
        book.close()
        return buf.getvalue()

    single_xlsx = make_xlsx_bytes([('FichaUnica', [['Equipo', 'BOMBA-1'], ['Potencia', 15]])])
    multi_xlsx = make_xlsx_bytes([
        ('Resumen', [['Motor', 'M-100']]),
        ('Electrico', [['Corriente', 42], ['Voltaje', 380]]),
    ])
    direct_xlsx = make_xlsx_bytes([('Directo', [['Tag', 'P-202'], ['Estado', 'Operativo']])])
    xml_xls = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<?mso-application progid="Excel.Sheet"?>'
        '<Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet" '
        'xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet">'
        '<Worksheet ss:Name="HojaXLS"><Table>'
        '<Row><Cell><Data ss:Type="String">Motor XLS</Data></Cell>'
        '<Cell><Data ss:Type="Number">77</Data></Cell></Row>'
        '</Table></Worksheet></Workbook>'
    ).encode('utf-8')

    # (a) Pre-staged single-sheet .xlsx
    st1 = django_client.post('/api/pdf/workbooks/stage-upload/', {
        'file': SimpleUploadedFile('single.xlsx', single_xlsx, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'),
    })
    assert st1.status_code in (200, 201), st1.content
    st1_data = st1.json()
    m1 = django_client.post(
        ref_plan['markers_url'],
        data=json.dumps({
            'page': 1, 'x': 0.15, 'y': 0.25, 'label': 'Btn Excel Single',
            'origin': 'upload', 'category_id': str(cat.pk),
            'staged_file_id': st1_data['staged_file_id'],
            'source_sheet': 'FichaUnica',
            'maintenance': {'last_date': '2026-10-01', 'interval': 3, 'unit': 'months'},
        }),
        content_type='application/json',
        HTTP_X_LIVE_PLAN=f'pdf/{cloud_key}',
        HTTP_X_LIVE_TOKEN=str(uuid4()),
    )
    assert m1.status_code == 201, m1.content

    # (b) Pre-staged multi-sheet .xlsx
    st2 = django_client.post('/api/pdf/workbooks/stage-upload/', {
        'file': SimpleUploadedFile('multi.xlsx', multi_xlsx, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'),
    })
    assert st2.status_code in (200, 201), st2.content
    st2_data = st2.json()
    assert len(st2_data.get('sheets') or []) == 2, st2_data
    m2 = django_client.post(
        ref_plan['markers_url'],
        data=json.dumps({
            'page': 1, 'x': 0.25, 'y': 0.35, 'label': 'Btn Excel Multi',
            'origin': 'upload', 'category_id': str(cat.pk),
            'staged_file_id': st2_data['staged_file_id'],
            'source_sheet': 'Electrico',
            'maintenance': {'last_date': '2026-10-01', 'interval': 3, 'unit': 'months'},
        }),
        content_type='application/json',
        HTTP_X_LIVE_PLAN=f'pdf/{cloud_key}',
        HTTP_X_LIVE_TOKEN=str(uuid4()),
    )
    assert m2.status_code == 201, m2.content
    m2_marker = m2.json()['marker']
    m2_wb = m2_marker.get('workbook') or {}
    if m2_wb.get('select_source_url'):
        sel2 = django_client.post(
            m2_wb['select_source_url'],
            data=json.dumps({
                'action': 'select_source',
                'source_workbook_id': m2_wb['id'],
                'source_sheet': 'Electrico',
            }),
            content_type='application/json',
            HTTP_X_LIVE_PLAN=f'pdf/{cloud_key}',
            HTTP_X_LIVE_TOKEN=str(uuid4()),
        )
        assert sel2.status_code == 200, sel2.content
        assert sel2.json()['marker'].get('source_sheet') == 'Electrico', sel2.json()

    # (c) Pre-staged .xls
    st3 = django_client.post('/api/pdf/workbooks/stage-upload/', {
        'file': SimpleUploadedFile('legacy.xls', xml_xls, content_type='application/vnd.ms-excel'),
    })
    assert st3.status_code in (200, 201), st3.content
    st3_data = st3.json()
    m3 = django_client.post(
        ref_plan['markers_url'],
        data=json.dumps({
            'page': 1, 'x': 0.35, 'y': 0.45, 'label': 'Btn Excel XLS',
            'origin': 'upload', 'category_id': str(cat.pk),
            'staged_file_id': st3_data['staged_file_id'],
            'source_sheet': st3_data['sheets'][0] if st3_data.get('sheets') else 'HojaXLS',
            'maintenance': {'last_date': '2026-10-01', 'interval': 3, 'unit': 'months'},
        }),
        content_type='application/json',
        HTTP_X_LIVE_PLAN=f'pdf/{cloud_key}',
        HTTP_X_LIVE_TOKEN=str(uuid4()),
    )
    assert m3.status_code == 201, m3.content

    # (d) Direct multipart upload (File without staged_file_id)
    m4 = django_client.post(
        ref_plan['markers_url'],
        data={
            'placement': json.dumps({
                'page': 1, 'x': 0.45, 'y': 0.55, 'label': 'Btn Excel Directo',
                'origin': 'upload', 'category_id': str(cat.pk),
                'maintenance': {'last_date': '2026-10-01', 'interval': 3, 'unit': 'months'},
            }),
            'file': SimpleUploadedFile('directo.xlsx', direct_xlsx, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'),
        },
        HTTP_X_LIVE_PLAN=f'pdf/{cloud_key}',
        HTTP_X_LIVE_TOKEN=str(uuid4()),
    )
    assert m4.status_code == 201, m4.content

    # (e) Ensure chunked workbook upload (>512 KB -> 2+ aligned PUT chunks) & synchronize cleanly
    import base64
    rng = os.urandom
    heavy_rows = [
        [f'Item {i}', base64.b64encode(rng(192)).decode('ascii')]
        for i in range(3600)
    ]
    heavy_xlsx = make_xlsx_bytes([('DatosPesados', heavy_rows)])
    assert len(heavy_xlsx) > 512 * 1024, len(heavy_xlsx)
    st5 = django_client.post('/api/pdf/workbooks/stage-upload/', {
        'file': SimpleUploadedFile('pesado.xlsx', heavy_xlsx, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'),
    })
    assert st5.status_code in (200, 201), st5.content
    st5_data = st5.json()
    m5 = django_client.post(
        ref_plan['markers_url'],
        data=json.dumps({
            'page': 1, 'x': 0.55, 'y': 0.65, 'label': 'Btn Excel Pesado',
            'origin': 'upload', 'category_id': str(cat.pk),
            'staged_file_id': st5_data['staged_file_id'],
            'source_sheet': 'DatosPesados',
            'maintenance': {'last_date': '2026-10-01', 'interval': 3, 'unit': 'months'},
        }),
        content_type='application/json',
        HTTP_X_LIVE_PLAN=f'pdf/{cloud_key}',
        HTTP_X_LIVE_TOKEN=str(uuid4()),
    )
    assert m5.status_code == 201, m5.content

    # Check status=1 availability includes live_revision/live_archived_revision BEFORE sync finishes
    status_res = django_client.get(f"/api/projects/?status=1&pdf={ref_plan['id']}")
    assert status_res.status_code == 200, status_res.content
    avail = status_res.json().get('availability') or {}
    assert avail.get('pdf', {}).get('live_revision') is not None, avail
    assert 'live_archived_revision' in (avail.get('pdf') or {}), avail

    import zipfile as _zipfile
    media_root = Path(publication.context()['media']).resolve()
    ready_op = None
    for _ in range(100):
        cand_op = PendingOperation.objects.filter(entity=cloud_key, state='pending').order_by('-created_at').first()
        if cand_op is not None and isinstance(cand_op.payload, dict) and cand_op.payload.get('content'):
            arch = (media_root / cand_op.payload['content']).resolve()
            if arch.exists():
                try:
                    with _zipfile.ZipFile(arch) as zf:
                        mf = json.loads(zf.read('manifest.json'))
                        lbls = {m.get('label') for m in mf.get('markers', [])}
                        if 'Btn Excel Pesado' in lbls:
                            ready_op = cand_op
                            break
                except Exception:
                    pass
        _time.sleep(0.05)
    assert ready_op is not None, 'PendingOperation archive with Btn Excel Pesado did not materialize in time'

    chunk_ranges = []
    commit_payload = {}

    class ChunkRecordingClient:
        def __init__(self, sess):
            self.session = sess

        def request(self, path, data=None, **kwargs):
            if path == '/publications/begin':
                commit_payload['begin'] = data
                return {'operation_id': data['operation_id']}
            if '/upload/' in path:
                headers = kwargs.get('extra_headers') or kwargs.get('headers') or {}
                if 'Content-Range' in headers:
                    chunk_ranges.append((path, headers['Content-Range']))
                binary = kwargs.get('binary', b'')
                if 'Content-Range' in headers and '/' in headers['Content-Range']:
                    rng = headers['Content-Range'].split(' ', 1)[1].split('/', 1)[0]
                    start_s, end_s = rng.split('-')
                    return {'offset': int(end_s) + 1}
                return {'offset': len(binary)}
            if path == '/publications/commit':
                commit_payload['commit'] = data
                return {
                    'id': pdf_drive_id, 'projectKey': cloud_key, 'revision': 'rev-excel-chunked',
                    'name': 'Plano Sincronizado', 'kind': 'pdf',
                    'source': pdf_drive_id, 'workbook': xlsx_drive_id,
                    'owner_username': 'company_owner', 'files': {'source': {'id': pdf_drive_id}, 'workbook': {'id': xlsx_drive_id}},
                }
            raise AssertionError(path)

    with patch('android_runtime.publication.SessionClient', ChunkRecordingClient):
        sync_res = publication.synchronize(publication.context())
    wb_chunks = [rng for p, rng in chunk_ranges if p.endswith('/upload/workbook')]
    assert len(wb_chunks) >= 2, f'Expected >=2 aligned workbook chunks (>512 KB), got {chunk_ranges}'
    assert wb_chunks[0].startswith('bytes 0-524287/'), wb_chunks[0]
    manifest_markers = {m['label']: m for m in commit_payload['begin']['manifest']['markers']}
    for expected_label in ('Btn Excel Single', 'Btn Excel Multi', 'Btn Excel XLS', 'Btn Excel Directo', 'Btn Excel Pesado'):
        assert expected_label in manifest_markers, manifest_markers.keys()
    manifest_sheets = {s.get('name') for s in commit_payload['begin']['manifest']['sheets']}
    assert 'Electrico' in manifest_sheets and len(manifest_sheets) >= 5, manifest_sheets
    saved_obj = SavedProject.objects.filter(pdf_plan_id=ref_plan['id']).first()
    assert saved_obj is not None and saved_obj.cloud_status == 'synced', getattr(saved_obj, 'cloud_status', None)

    # 9. _skip_cloud_queue on open_project, 3-way auto-rebase on 409 (disjoint buttons+sheets), real conflict & multi-discard
    import hashlib
    from copy import deepcopy
    from django.utils import timezone
    from android_runtime.models import RemoteReference
    from android_runtime.sync import manifest_sync_snapshot, merge_project_conflict
    from mobileApp.models import PdfMarker, PdfPlan, SavedProject
    from mobileApp.project_service import export_project
    from mobileApp.xlsx_package import append_sheet, sheet_names, sheet_revisions_bytes

    def make_sheet_wb(sheet_title, cell_value):
        wb = Workbook()
        ws = wb.active
        ws.title = sheet_title
        ws['A1'] = cell_value
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    base_plan = PdfPlan.objects.get(pk=ref_plan['id'])
    # Ensure base plan has a clean SavedProject row & sync_base
    base_archive = export_project('pdf', base_plan)
    import zipfile as _zf
    with _zf.ZipFile(io.BytesIO(base_archive)) as _pkg:
        base_manifest = json.loads(_pkg.read('manifest.json'))
        base_book = _pkg.read('workbooks/w1.xlsx')
        base_pdf = _pkg.read(base_manifest['source'])
    base_pdf_md5 = hashlib.md5(base_pdf).hexdigest()
    base_pdf_size = len(base_pdf)
    base_snap = manifest_sync_snapshot(base_manifest, sheet_hashes=sheet_revisions_bytes(base_book))

    # 9a. Test pure 3-way merge: remote adds BtnA+HojaA, local adds BtnB+HojaB -> both preserved
    wb_a = make_sheet_wb('HojaA', 'ValA')
    wb_b = make_sheet_wb('HojaB', 'ValB')
    remote_book, actual_a = append_sheet(base_book, wb_a, 'HojaA', requested='HojaA')
    local_book, actual_b = append_sheet(base_book, wb_b, 'HojaB', requested='HojaB')
    remote_manifest = deepcopy(base_manifest)
    remote_manifest['markers'].append({
        'page': 1, 'x': 0.2, 'y': 0.2, 'label': 'BtnA', 'sheet': actual_a, 'workbook': 'w1',
        'has_area': False, 'maintenance_key': str(uuid4()),
    })
    remote_manifest['sheets'].append({
        'name': actual_a, 'is_listing': False, 'is_primary': False, 'is_protected': False, 'listing_order': 0,
    })
    local_manifest = deepcopy(base_manifest)
    local_manifest['markers'].append({
        'page': 1, 'x': 0.8, 'y': 0.8, 'label': 'BtnB', 'sheet': actual_b, 'workbook': 'w1',
        'has_area': False, 'maintenance_key': str(uuid4()),
    })
    local_manifest['sheets'].append({
        'name': actual_b, 'is_listing': False, 'is_primary': False, 'is_protected': False, 'listing_order': 0,
    })
    merged_res = merge_project_conflict(base_snap, local_manifest, local_book, remote_manifest, remote_book)
    assert merged_res is not None, 'Disjoint button+sheet additions must auto-merge cleanly'
    merged_manifest, merged_book = merged_res
    merged_labels = {m.get('label') for m in merged_manifest['markers']}
    assert 'BtnA' in merged_labels and 'BtnB' in merged_labels, merged_labels
    merged_names = set(sheet_names(merged_book))
    assert actual_a in merged_names and actual_b in merged_names, merged_names

    # 9b. Test real conflict: both sides modify the same marker -> merge returns None
    target_key = base_manifest['markers'][0].get('maintenance_key')
    if target_key:
        r_conflict = deepcopy(base_manifest)
        l_conflict = deepcopy(base_manifest)
        r_conflict['markers'][0]['label'] = 'EditRemote'
        l_conflict['markers'][0]['label'] = 'EditLocal'
        assert merge_project_conflict(base_snap, l_conflict, base_book, r_conflict, base_book) is None

    # 9c. Full publication.synchronize auto-rebase on 409 end-to-end
    rb_ref, _ = RemoteReference.objects.update_or_create(
        pk=cloud_key,
        defaults={
            'revision': 'rev-base-rebase',
            'metadata': {
                'id': pdf_drive_id, 'source': pdf_drive_id, 'workbook': xlsx_drive_id,
                'source_md5': base_pdf_md5, 'source_size': base_pdf_size,
                'source_name': base_plan.source.name,
                'sync_base': base_snap,
            },
        },
    )
    PendingOperation.objects.filter(entity=cloud_key).delete()
    saved_rb = SavedProject.objects.filter(pdf_plan=base_plan).first()
    if saved_rb is None:
        saved_rb = SavedProject(pdf_plan=base_plan, name=base_plan.name, content=base_archive)
    saved_rb._skip_cloud_queue = True
    saved_rb.content = base_archive
    saved_rb.saved_at = timezone.now()
    saved_rb.cloud_status = 'synced'
    saved_rb.save()
    assert not PendingOperation.objects.filter(entity=cloud_key).exists(), '_skip_cloud_queue must prevent phantom op'

    # Prepare local archive containing BtnB on top of base_rev
    local_buf = io.BytesIO()
    with _zf.ZipFile(local_buf, 'w', _zf.ZIP_DEFLATED) as _out:
        _out.writestr('manifest.json', json.dumps(local_manifest, ensure_ascii=False))
        _out.writestr(local_manifest['source'], base_pdf)
        _out.writestr('workbooks/w1.xlsx', local_book)
    saved_rb._skip_cloud_queue = True
    saved_rb.content = local_buf.getvalue()
    saved_rb.saved_at = timezone.now()
    saved_rb.cloud_status = 'pending'
    saved_rb.save()

    rebase_op = PendingOperation.objects.create(
        entity=cloud_key, kind='project', state='pending',
        payload={
            'saved_id': saved_rb.pk, 'content': saved_rb.__dict__['content'],
            'saved_at': saved_rb.saved_at.isoformat(), 'kind': 'pdf',
            'plan_id': base_plan.pk, 'name': base_plan.name, 'live': True,
            'base_revision': 'rev-base-rebase',
            'company_id': session['user']['company_id'],
            'principal_id': session['user']['principal_id'],
        },
    )
    begin_calls = []

    class RebaseCloudClient:
        def __init__(self, _sess): self.session = deepcopy(_sess)
        def request(self, path, data=None, **kwargs):
            if path == '/publications/begin':
                begin_calls.append((data['operation_id'], data['base_revision'], [m.get('label') for m in data['manifest']['markers']]))
                if data['base_revision'] == 'rev-base-rebase':
                    raise CloudError('El proyecto cambió en la nube. Se conserva tu copia local para revisar los cambios.', 409)
                assert data['base_revision'] == 'rev-remote-new', data['base_revision']
                labels = {m.get('label') for m in data['manifest']['markers']}
                assert 'BtnA' in labels and 'BtnB' in labels, labels
                return {'operation_id': data['operation_id']}
            if path == f'/projects/{pdf_drive_id}':
                return {
                    'id': pdf_drive_id, 'projectKey': cloud_key, 'revision': 'rev-remote-new',
                    'name': base_plan.name, 'kind': 'pdf', 'source': pdf_drive_id, 'workbook': xlsx_drive_id,
                    'can_edit': True, 'owner_username': 'company_owner',
                    'source_md5': base_pdf_md5, 'source_size': base_pdf_size,
                    'workbook_md5': hashlib.md5(remote_book).hexdigest(),
                    'manifest': remote_manifest,
                    'supports_sheet_delta': False,
                }
            if path == f'/files/{xlsx_drive_id}':
                Path(kwargs['output']).write_bytes(remote_book)
                return {}
            if path.startswith('/publications/') and '/upload/' in path:
                if kwargs.get('method') == 'PUT':
                    cr = (kwargs.get('extra_headers') or {}).get('Content-Range', '')
                    end_byte = int(cr.split(' ', 1)[1].split('/', 1)[0].split('-', 1)[1]) if cr else len(kwargs.get('binary', b'')) - 1
                    return {'offset': end_byte + 1}
                return {'offset': 0}
            if path == '/publications/commit':
                return {
                    'id': pdf_drive_id, 'projectKey': cloud_key, 'revision': 'rev-merged-final',
                    'name': base_plan.name, 'kind': 'pdf', 'source': pdf_drive_id, 'workbook': xlsx_drive_id,
                    'owner_username': 'company_owner',
                    'files': {'source': {'id': pdf_drive_id}, 'workbook': {'id': xlsx_drive_id}},
                }
            raise AssertionError(path)

    with patch('android_runtime.publication.SessionClient', RebaseCloudClient):
        publication.synchronize(publication.context(), only_ids=[rebase_op.pk])
    rebase_op.refresh_from_db()
    assert rebase_op.state == 'done', (rebase_op.state, rebase_op.error)
    assert len(begin_calls) == 2 and begin_calls[0][0] != begin_calls[1][0], begin_calls
    saved_rb.refresh_from_db()
    assert saved_rb.cloud_status == 'synced', saved_rb.cloud_status

    # 9d. Multiple conflicts cleared in one discard call + project_version exposes has_conflict
    c1 = PendingOperation.objects.create(
        entity=cloud_key, kind='project', state='conflict', error='Conflicto 1',
        payload={'plan_id': base_plan.pk, 'saved_id': saved_rb.pk, 'name': base_plan.name, 'kind': 'pdf'},
    )
    c2 = PendingOperation.objects.create(
        entity=cloud_key, kind='project', state='conflict', error='Conflicto 2',
        payload={'plan_id': base_plan.pk, 'saved_id': saved_rb.pk, 'name': base_plan.name, 'kind': 'pdf'},
    )
    c_pend = PendingOperation.objects.create(
        entity=cloud_key, kind='project', state='pending', attempts=0,
        payload={'plan_id': base_plan.pk, 'saved_id': saved_rb.pk, 'name': base_plan.name, 'kind': 'pdf'},
    )
    ver_res = json.loads(engine.dispatch(json.dumps({
        'url': f'/api/projects/pdf/{base_plan.pk}/version/?live=1', 'method': 'GET',
    })))
    ver_data = json.loads(ver_res['text'])
    assert ver_data['has_conflict'] is True and ver_data['remote'] is False and ver_data['conflict_discard_url'], ver_data
    d_res = json.loads(engine.dispatch(json.dumps({
        'url': ver_data['conflict_discard_url'], 'method': 'POST',
        'headers': {'Content-Type': 'application/json'}, 'body': '{}',
    })))
    assert d_res['status'] == 200, d_res
    assert not PendingOperation.objects.filter(entity=cloud_key, state__in=['conflict', 'pending']).exists()
    print('[OK] 9. _skip_cloud_queue, 3-way auto-rebase on 409, conflict exposure, and multi-conflict discard verified')

    subprocess.run(
        ['node', '--check', str(ROOT / 'android/app/src/main/assets/static/mobileApp/project-workflow.js')],
        check=True,
    )
    print('[OK] 8. Excel button imports (.xlsx single/multi, .xls, multipart), >512KB chunked sync, and availability check passed')
finally:
    from django.db import connections
    import logging
    connections.close_all()
    logging.shutdown()
    try:
        shutil.rmtree(DATA_DIR.name, ignore_errors=True)
    except Exception:
        pass
    try:
        DATA_DIR.cleanup()
    except Exception:
        pass
