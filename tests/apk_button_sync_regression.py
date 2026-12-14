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
