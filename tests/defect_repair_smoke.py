"""End-to-end Android runtime smoke test for owner display, defects, repairs, and history."""
import base64
import contextlib
import copy
import io
import json
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode
from uuid import uuid4

from PIL import Image
from pypdf import PdfWriter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
from android_runtime import engine


def make_jpeg_bytes():
    stream = io.BytesIO()
    Image.new('RGB', (40, 30), (200, 60, 20)).save(stream, format='JPEG')
    return stream.getvalue()


with tempfile.TemporaryDirectory(prefix='planos-defect-smoke-', ignore_cleanup_errors=True) as directory, contextlib.ExitStack() as cleanup:
    engine.initialize(directory, json.dumps({'apiBase': 'https://test.supabase.co/functions/v1/mobile-api'}))
    from android_runtime import hooks, inbox, publication
    from django.db import connections
    cleanup.callback(connections.close_all)
    company_id = str(uuid4())
    owner_identity = {
        'principal_id': 'owner:' + company_id, 'company_id': company_id, 'username': 'company_owner',
        'rut': '12345678-5', 'first_name': 'Luis', 'last_name': 'Ochoa', 'role': 'administrator',
        'primary_administrator': True, 'company_name': 'Empresa de prueba', 'base_color': '#a04a00',
    }
    directory_payload = {
        'users': [
            {'id': 1, 'username': 'company_owner', 'first_name': 'Luis', 'last_name': 'Ochoa', 'is_active': True, 'role': 'administrator', 'primary_administrator': True, 'rut': '12345678-5', 'recipient_key': f'admin:{company_id}'},
            {'id': 2, 'username': 'company_member_2', 'first_name': 'Ana', 'last_name': 'Operadora', 'is_active': True, 'role': 'worker', 'primary_administrator': False, 'rut': '11111111-1', 'recipient_key': 'user:2'},
            {'id': 3, 'username': 'company_member_3', 'first_name': 'Carlos', 'last_name': 'Admin', 'is_active': True, 'role': 'administrator', 'primary_administrator': False, 'rut': '22222222-2', 'recipient_key': 'user:3'},
            {'id': 4, 'username': 'company_member_4', 'first_name': 'Elena', 'last_name': 'Visor', 'is_active': True, 'role': 'viewer', 'primary_administrator': False, 'rut': '33333333-3', 'recipient_key': 'user:4'},
        ],
        'categories': [],
    }

    def call(url, body=None, multipart=None, expected_ok=True):
        req = {'url': url, 'method': 'POST' if body is not None or multipart is not None else 'GET',
               'headers': {'Content-Type': 'application/json'}}
        if body is not None:
            req['body'] = json.dumps(body)
        if multipart is not None:
            req['multipart'] = multipart
        res = json.loads(engine.dispatch(json.dumps(req)))
        if expected_ok and res['status'] >= 400:
            raise AssertionError((url, res))
        ctype = res['headers'].get('Content-Type', '')
        return json.loads(res['text']) if 'application/json' in ctype else res

    def post_form(url, fields, files=None):
        multipart = [{'name': k, 'value': v} for k, v in fields.items()]
        for idx, (field_name, filename, content_type, data) in enumerate(files or []):
            ident = f'{idx:032x}'
            engine.upload_chunk(ident, base64.b64encode(data).decode())
            multipart.append({'name': field_name, 'file': ident, 'filename': filename, 'type': content_type})
        return json.loads(engine.dispatch(json.dumps({'url': url, 'method': 'POST', 'headers': {}, 'multipart': multipart})))

    def fake_cloud(path, data=None, **kwargs):
        if path == '/auth/login':
            return {'user': owner_identity, 'access_token': 'tok-1', 'offline_until': time.time() + 86400}
        if path == '/directory':
            return directory_payload
        raise AssertionError('Unexpected cloud path: ' + path)

    hooks.directory_expiry.clear()
    with patch('android_runtime.engine.secret_store'), patch('android_runtime.cloud.request', side_effect=fake_cloud):
        call('/')
        call('/api/auth/login/', {'username': '12345678-5', 'password': 'pw'})

    # 1. Verify owner_name and button maintenance_defects editing & recipient options.
    pdf_bytes = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=600, height=800)
    writer.write(pdf_bytes)
    engine.upload_chunk('b' * 32, base64.b64encode(pdf_bytes.getvalue()).decode())
    imported = call('/api/pdf/plans/import/', multipart=[{'name': 'file', 'file': 'b' * 32, 'filename': 'planta.pdf', 'type': 'application/pdf'}])
    plan = imported.get('plan', imported)
    assert plan['owner_name'] == 'Luis Ochoa', plan

    marker = call(plan['markers_url'], {'page': 1, 'x': 0.3, 'y': 0.4, 'label': 'Compresor'})['marker']
    with patch('android_runtime.cloud.request', side_effect=fake_cloud):
        details = call(marker['details_url'])
    assert details['can_assign_repair'] is True
    assert {o['value'] for o in details['defect_recipient_options']} == {f'admin:{company_id}', 'user:2', 'user:3', 'user:4'}
    worker_opt = next(o for o in details['defect_recipient_options'] if o['value'] == 'user:2')
    viewer_opt = next(o for o in details['defect_recipient_options'] if o['value'] == 'user:4')
    assert worker_opt['can_repair'] is True and viewer_opt['can_repair'] is False

    # Edit defects & assign repair on draft plan -> publish -> verify lock & export roundtrip.
    draft_plan = call(plan['draft_url'], {})['plan']
    draft_marker = draft_plan['markers'][0]
    with patch('android_runtime.cloud.request', side_effect=fake_cloud):
        updated = call(draft_marker['details_url'], {
            'name': 'Compresor',
            'maintenance_defects': [
                {'key': 'Válvula', 'value': 'Fuga de aire', 'urgency': 9, 'recipient': 'user:2', 'assign_repair': True},
            ],
        })
    assert updated['button']['has_maintenance_defects'] is True
    assert len(updated['maintenance_defects']) == 1
    repair_id = updated['maintenance_defects'][0]['repair_id']
    assert repair_id

    with patch('android_runtime.cloud.request', side_effect=fake_cloud):
        saved_res = call(draft_plan['save_project_url'], {})
    published_plan = saved_res.get('published_plan') or saved_res.get('plan') or call(plan['detail_url'])
    assert published_plan['markers'][0]['has_maintenance_defects'] is True

    # Re-reading button details on published/draft confirms repair_id is locked locally.
    with patch('android_runtime.cloud.request', side_effect=fake_cloud):
        recheck = call(marker['details_url'])
    assert repair_id in recheck['locked_repairs']

    # Verify export_project preserves maintenance_defects and repair_id.
    from mobileApp.models import PdfPlan
    from mobileApp.project_service import export_project
    from zipfile import ZipFile
    bundle = export_project('pdf', PdfPlan.objects.get(pk=plan['id']))
    with ZipFile(io.BytesIO(bundle)) as zf:
        manifest = json.loads(zf.read('manifest.json'))
    assert manifest['markers'][0]['maintenance_defects'][0]['repair_id'] == repair_id

    # Verify sync_project_repair_state handles remote-owner-unknown, resolved_defects, and latest_maintenances.
    from mobileApp.models import LatestMaintenance, PdfMarker
    PdfPlan.objects.filter(pk=plan['id']).update(owner_username='remote-owner-unknown')
    unknown_detail = call(f"/api/pdf/plans/{plan['id']}/")
    assert unknown_detail['owner_name'] == ''

    from android_runtime.models import PendingOperation
    PendingOperation.objects.filter(kind='project').update(state='done')
    from android_runtime.views import sync_project_repair_state
    local_plan = PdfPlan.objects.get(pk=plan['id'])
    mkey = str(local_plan.markers.first().maintenance_key)
    sync_project_repair_state({
        'projectKey': local_plan.cloud_key,
        'owner_username': 'company_member_2',
        'active_repairs': [],
        'resolved_defects': [repair_id],
        'latest_maintenances': [{'maintenance_key': mkey, 'title': 'M1', 'description': 'Desc', 'performed_on': '2026-12-07'}],
    }, local_plan)
    assert PdfMarker.objects.get(pk=marker['id']).maintenance_defects == []
    assert LatestMaintenance.objects.filter(pk=mkey).exists()
    reloaded = call(f"/api/pdf/plans/{plan['id']}/")
    assert reloaded['owner_name'] == 'Ana Operadora'
    assert reloaded['markers'][0]['has_unscheduled_maintenance_result'] is True

    # 2. Verify worker session directory without RUT works cleanly.
    worker_identity = {
        'principal_id': 'member:2', 'company_id': company_id, 'username': 'company_member_2',
        'rut': '11111111-1', 'first_name': 'Ana', 'last_name': 'Operadora', 'role': 'worker',
        'primary_administrator': False, 'company_name': 'Empresa de prueba', 'base_color': '#a04a00',
    }
    worker_dir = {
        'users': [{k: v for k, v in u.items() if k not in ('rut', 'rut_is_test')} for u in directory_payload['users']],
        'categories': [],
    }
    hooks.directory_expiry.clear()
    with patch('android_runtime.engine.secret_store'), patch('android_runtime.cloud.request', side_effect=lambda p, *a, **kw: (
        {'user': worker_identity, 'access_token': 'tok-w', 'offline_until': time.time() + 86400} if p == '/auth/login' else worker_dir
    )):
        call('/api/auth/login/', {'username': '11111111-1', 'password': 'pw'})
        worker_cat = hooks.android_recipient_catalog()
    assert f'admin:{company_id}' in worker_cat and 'user:2' in worker_cat

    # Switch back to admin for inbox, submit_repair (offline + sync + online), review, decline, image, history.
    hooks.directory_expiry.clear()
    with patch('android_runtime.engine.secret_store'), patch('android_runtime.cloud.request', side_effect=fake_cloud):
        call('/')
        call('/api/auth/login/', {'username': '12345678-5', 'password': 'pw'})

    rep_a = str(uuid4())
    rep_b = str(uuid4())
    inbox_snapshot = {
        'revision': 'rev-inbox-1',
        'reviews': [],
        'items': [
            {
                'pk': 10, 'kind': 'defect', 'day': '2026-12-07', 'button_deleted': False,
                'sender_name': 'Luis Ochoa', 'plan_name': 'Planta Norte', 'button_name': 'Compresor',
                'message': 'Urgencia 9,0/10 · Válvula · Compresor', 'description': 'Fuga de aire',
                'repair_id': None, 'can_dismiss': True,
            },
            {
                'pk': 11, 'kind': 'repair', 'day': '2026-12-07', 'button_deleted': False,
                'plan_name': 'Planta Norte', 'button_name': 'Compresor', 'message': 'Urgencia 9,0/10 · Válvula · Compresor',
                'repair_id': rep_a, 'can_dismiss': False,
                'repair': {
                    'pk': rep_a, 'id': rep_a, 'piece': 'Válvula', 'defect': 'Fuga de aire',
                    'assigner_name': 'Carlos Admin', 'assignee_name': 'Luis Ochoa',
                    'status': 'open', 'attempt': 0, 'assigned_by_me': False,
                    'maintenance_result': '', 'repair_feedback': '', 'maintenance_feedback': '', 'evidence': [],
                },
            },
            {
                'pk': 12, 'kind': 'inspect', 'day': '2026-12-07', 'button_deleted': False,
                'plan_name': 'Planta Norte', 'button_name': 'Bomba 2', 'message': 'Ana solicita validar el arreglo de Sello.',
                'repair_id': rep_b, 'can_dismiss': False,
                'repair': {
                    'pk': rep_b, 'id': rep_b, 'piece': 'Sello', 'defect': 'Goteo',
                    'assigner_name': 'Luis Ochoa', 'assignee_name': 'Ana Operadora',
                    'status': 'review', 'attempt': 1, 'performed_on': '2026-12-07',
                    'title': 'Sello nuevo', 'description': 'Cambiado',
                    'maintenance_result': 'pending', 'maintenance_title': 'Mantención general',
                    'maintenance_description': 'Completa', 'assigned_by_me': True,
                    'evidence': [{'pk': 77, 'maintenance': False}, {'pk': 78, 'maintenance': True}],
                },
            },
        ],
        'events': [
            {'id': '10:defect:2026-12-07::', 'kind': 'defect'},
            {'id': '11:repair:2026-12-07:::open:0', 'kind': 'repair'},
            {'id': '12:inspect:2026-12-07:::review:1', 'kind': 'inspect'},
        ],
    }

    def fake_inbox_cloud(path, *a, **kw):
        if '/inbox/changes' in path:
            return {'changed': True}
        return copy.deepcopy(inbox_snapshot)

    with patch('android_runtime.cloud.request', side_effect=fake_inbox_cloud):
        synced = call('/notificaciones/sincronizar/')
    assert synced['changed'] is True and 'Desperfecto de mantención' in synced['html']

    with patch('android_runtime.cloud.request', side_effect=AssertionError('GET /notificaciones/ must be local-first')):
        html = call('/notificaciones/')['text']
    assert 'Desperfecto de mantención' in html
    assert 'Informar arreglo' in html and 'Eliminar solicitud de arreglo' in html
    assert 'Revisar reporte' in html and 'repair-dialogs.js' in html
    assert '/notificaciones/arreglos/imagen/77/' in html

    events = list(inbox.delivery_events(copy.deepcopy(inbox_snapshot)))
    assert len(events) == 3
    for ev in events:
        assert '<dialog' not in ev['body'] and '<form' not in ev['body'], ev

    # Test offline submit_repair -> queues PendingOperation(kind='repair') -> syncs via publication.synchronize.
    jpeg = make_jpeg_bytes()
    from android_runtime.cloud import CloudError
    from android_runtime.models import PendingOperation

    class OfflineClient:
        def __init__(self, session): self.session = copy.deepcopy(session)
        def request(self, *a, **kw): raise CloudError('Sin conexión', 503)

    with patch('android_runtime.publication.SessionClient', OfflineClient):
        queued_res = post_form(f'/notificaciones/arreglos/{rep_a}/informar/', {
            'attempt': '0', 'title': 'Arreglo offline', 'description': 'Cambio junta',
            'performed_on': '2026-12-07', 'full_maintenance': 'on',
            'maintenance_title': 'General', 'maintenance_description': 'Revisión total',
        }, files=[('images', 'fix.jpg', 'image/jpeg', jpeg), ('maintenance_images', 'm1.jpg', 'image/jpeg', jpeg)])
    assert queued_res['status'] == 202, queued_res
    op = PendingOperation.objects.get(kind='repair')
    assert op.state == 'pending' and len(op.payload['photos']) == 2

    # Verify inbox renders queued repair as awaiting review while offline (0 cloud calls).
    with patch('android_runtime.cloud.request', side_effect=AssertionError('Offline inbox must be local-first')):
        queued_html = call('/notificaciones/')['text']
    assert 'Se enviará cuando haya conexión' in queued_html

    uploaded_calls = []
    class OnlineRepairClient:
        def __init__(self, session): self.session = copy.deepcopy(session)
        def request(self, path, data=None, **kwargs):
            uploaded_calls.append((path, kwargs.get('method', 'POST' if data is not None else 'GET')))
            if path.startswith('/inbox/repairs/submit/'):
                assert len(data['photos']) == 2 and data['full_maintenance'] is True
                return {'committed': False, 'operation_id': data['operation_id']}
            if path.startswith('/inbox/repairs/upload/'):
                assert kwargs['body_file'].is_file()
                return {'saved': True}
            if path.startswith('/inbox/repairs/confirm/'):
                return {'committed': True}
            raise AssertionError(path)

    with patch('android_runtime.publication.SessionClient', OnlineRepairClient):
        sync_res = publication.synchronize(publication.context())
    assert sync_res['count'] == 0 and PendingOperation.objects.get(pk=op.pk).state == 'done'
    assert [m for _, m in uploaded_calls] == ['POST', 'PUT', 'PUT', 'POST']

    # Test review_repair, decline_repair, repair_image, repair_history, delete_repair_history.
    with patch('android_runtime.cloud.request', return_value={'saved': True}) as mock_rev:
        rev_res = post_form(f'/notificaciones/arreglos/{rep_b}/revisar/', {
            'attempt': '1', 'repair_decision': 'accept', 'maintenance_decision': 'accept',
        })
    assert rev_res['status'] == 200 and mock_rev.call_args[0][0] == f'/inbox/repairs/review/{rep_b}'

    with patch('android_runtime.cloud.request', return_value={'saved': True}) as mock_dec:
        dec_res = post_form(f'/notificaciones/arreglos/{rep_a}/declinar/', {})
    assert dec_res['status'] == 200 and mock_dec.call_args[0][0] == f'/inbox/repairs/decline/{rep_a}'

    with patch('android_runtime.cloud.binary_response', return_value=jpeg):
        img_res = call('/notificaciones/arreglos/imagen/77/')
    assert img_res['status'] == 200 and img_res['headers']['Content-Type'] == 'image/jpeg'

    hist_payload = {'items': [{
        'pk': rep_b, 'piece': 'Sello', 'button_name': 'Bomba 2', 'plan_name': 'Planta Norte',
        'defect': 'Goteo', 'title': 'Sello nuevo', 'description': 'Cambiado',
        'performed_on': '2026-12-07', 'assignee_name': 'Ana Operadora', 'assigner_name': 'Luis Ochoa',
    }]}
    with patch('android_runtime.cloud.request', return_value=hist_payload):
        hist_html = call('/desperfectos/historial/')['text']
    assert 'Historial de desperfectos' in hist_html and 'Sello nuevo' in hist_html and 'native/notifications.js' in hist_html

    with patch('android_runtime.cloud.request', return_value={'deleted': True}) as mock_del:
        del_res = post_form(f'/desperfectos/historial/{rep_b}/eliminar/', {'confirm': 'yes'})
    assert del_res['status'] == 200 and json.loads(del_res['text'])['url'] == '/desperfectos/historial/'
    assert mock_del.call_args[0][0] == f'/repairs/history/{rep_b}/delete'

    print('PASS: owner display, defects, recipient options, repair queue/sync, review, decline, evidence, and history.')
