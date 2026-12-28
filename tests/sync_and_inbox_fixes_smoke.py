"""Regression tests for publication rotation, metadata-only rebase, sheet collisions, and inbox delivery."""
import hashlib
import io
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path
from unittest import mock
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'android_runtime.settings')
os.environ.setdefault('PLANOS_ANDROID_SECRET', 'test-secret-key-for-sync-and-inbox-1234567890')


def make_workbook_bytes(sheet_title='Hoja1', cell_val='v1'):
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title
    ws['A1'] = cell_val
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


with tempfile.TemporaryDirectory(prefix='sync-inbox-smoke-', ignore_cleanup_errors=True) as tmp:
    data_root = Path(tmp)
    os.environ['PLANOS_ANDROID_DATA'] = str(data_root)

    import django
    django.setup()

    from django.contrib.auth import get_user_model
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.db import connections
    from django.utils import timezone
    from android_runtime import engine, inbox, publication, sync
    from android_runtime.cloud import CloudError
    from android_runtime.models import PendingOperation, RemoteReference
    from mobileApp.file_content import write_content
    from mobileApp.models import PdfPlan, SavedProject, WorkbookDocument

    try:
        engine.data_root = data_root
        session = {
            'user': {
                'company_id': '33333333-3333-4333-8333-333333333333',
                'principal_id': 'owner:33333333-3333-4333-8333-333333333333',
                'username': 'company_owner',
                'role': 'administrator',
                'primary_administrator': True,
                'rut': '12345678-5',
                'company_name': 'Empresa Test',
            },
        }
        engine.activate(session)
        owner = get_user_model().objects.get(username='company_owner')
        pdf_bytes = b'%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n'
        pdf_md5 = hashlib.md5(pdf_bytes).hexdigest()
        pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
        wb_bytes = make_workbook_bytes('Hoja1', 'base')
        wb_ref = write_content(wb_bytes, 'xlsx')
        doc = WorkbookDocument.objects.create(name='libro.xlsx', content=wb_bytes, plan_mode='template', updated_by=owner)
        plan = PdfPlan.objects.create(
            name='Plano Test',
            source=SimpleUploadedFile('plano.pdf', pdf_bytes),
            size=len(pdf_bytes),
            pages=[{'width': 600, 'height': 800}],
            imported_by=owner,
            owner_username='company_owner',
            cloud_key='proj_test_1',
            cloud_origin='drive_pdf_1',
            workbook=doc,
        )
        saved = SavedProject.objects.create(
            pdf_plan=plan,
            name=plan.name,
            content='',
            saved_by=owner,
            cloud_status='error',
            cloud_error='La operación ya tiene otro contenido. Guarda nuevamente el plano.',
        )
        # Verify hooks.saved_project generated cloud_operation_id, then clear so we control the exact queue below
        hook_ops = list(PendingOperation.objects.filter(entity=plan.cloud_key))
        assert len(hook_ops) == 1 and hook_ops[0].payload.get('cloud_operation_id')
        PendingOperation.objects.filter(entity=plan.cloud_key).delete()
        saved_at = saved.saved_at.isoformat()
        original_cloud_id = str(uuid4())
        RemoteReference.objects.create(
            pk=plan.cloud_key,
            revision='rev_1',
            metadata={
                'id': 'drive_pdf_1',
                'source': 'drive_pdf_1',
                'workbook': 'drive_wb_1',
                'metadata_revision': 'meta_1',
                'source_md5': pdf_md5,
                'source_sha256': pdf_sha,
                'source_size': len(pdf_bytes),
                'source_name': plan.source.name,
                'sync_base': sync.manifest_sync_snapshot({
                    'name': plan.name,
                    'sectors': [],
                    'display_settings': {},
                    'markers': [],
                }, sheet_hashes={}),
            },
        )
        op_stuck = PendingOperation.objects.create(
            entity=plan.cloud_key,
            kind='project',
            state='conflict',
            error='Otro usuario guardó cambios más recientes en la nube (La operación ya tiene otro contenido. Guarda nuevamente el plano.).',
            payload={
                'saved_id': saved.pk,
                'saved_at': saved_at,
                'plan_id': plan.pk,
                'kind': 'pdf',
                'name': plan.name,
                'content': '',
                'base_revision': 'rev_1',
                'base_metadata_revision': 'meta_1',
                'cloud_operation_id': original_cloud_id,
                'company_id': session['user']['company_id'],
                'principal_id': session['user']['principal_id'],
            },
        )
        # Queue a second save behind it to verify chaining rotates cloud_operation_id
        later_cloud_id = str(uuid4())
        op_later = PendingOperation.objects.create(
            entity=plan.cloud_key,
            kind='project',
            state='pending',
            created_at=op_stuck.created_at + timezone.timedelta(seconds=1),
            payload={
                'saved_id': saved.pk,
                'saved_at': saved_at,
                'plan_id': plan.pk,
                'kind': 'pdf',
                'name': plan.name,
                'content': '',
                'base_revision': 'rev_1',
                'base_metadata_revision': 'meta_1',
                'cloud_operation_id': later_cloud_id,
                'company_id': session['user']['company_id'],
                'principal_id': session['user']['principal_id'],
            },
        )

        seen_calls = []

        def fake_publish(operation, work, client, progress, first_attempt=False, out_meta=None):
            seen_calls.append((operation.pk, operation.payload.get('cloud_operation_id'), operation.payload.get('supersedes_operation_id'), operation.payload.get('base_revision')))
            if len(seen_calls) == 1:
                raise CloudError('La operación ya tiene otro contenido. Guarda nuevamente el plano.', 409)
            n = len(seen_calls)
            return {
                'id': 'drive_pdf_1',
                'source': 'drive_pdf_1',
                'workbook': 'drive_wb_1',
                'projectKey': plan.cloud_key,
                'revision': f'rev_{n}',
                'metadata_revision': f'meta_{n}',
                'live_revision': f'1:{n}:live_content_{n}',
                'content_revision': f'live_content_{n}',
            }

        work = {'alias': 'default', 'media': Path(engine.active_directory) / 'media', 'session': session}
        with mock.patch.object(publication, 'publish_project', side_effect=fake_publish):
            res = publication._synchronize(work, only_ids=None)
        assert res['count'] == 0, f'Expected both ops done, got {res}'
        op_stuck.refresh_from_db()
        op_later.refresh_from_db()
        assert op_stuck.state == 'done'
        assert op_later.state == 'done'
        assert seen_calls[0][1] != original_cloud_id, 'Healed stuck conflict must rotate cloud_operation_id'
        assert seen_calls[0][2] == original_cloud_id, 'Healed stuck conflict must set supersedes_operation_id'
        assert seen_calls[1][1] != seen_calls[0][1], '409 mismatch retry must rotate cloud_operation_id'
        assert seen_calls[1][2] == seen_calls[0][1], '409 mismatch retry must supersede previous attempt'
        assert seen_calls[2][1] != later_cloud_id, 'Chained later op must rotate cloud_operation_id'
        assert seen_calls[2][2] == later_cloud_id, 'Chained later op must set supersedes_operation_id'
        assert seen_calls[2][3] == 'rev_2', 'Chained later op must rebase onto rev_2'
        ref = RemoteReference.objects.get(pk=plan.cloud_key)
        assert ref.metadata.get('live_revision') == '1:3:live_content_3'
        assert ref.metadata.get('content_revision') == 'live_content_3'
        print('[OK] publication auto-heal, 409 content rotation, live_revision persistence, and later op chaining')

        # 2. _try_rebase_project_operation triggers when remote_rev == base_revision but metadata_revision drifted
        local_manifest = {
            'format': 'motor-plan-project',
            'version': 3,
            'kind': 'pdf',
            'name': plan.name,
            'owner_username': 'company_owner',
            'workbook': 'w1',
            'workbook_mode': 'template',
            'sectors': [],
            'display_settings': {},
            'sheets': [{'name': 'Hoja1', 'is_listing': False, 'is_primary': False, 'is_protected': False, 'listing_order': 0}],
            'workbooks': [{'key': 'w1', 'name': 'libro.xlsx', 'path': 'workbooks/w1.xlsx'}],
            'markers': [{'page': 1, 'x': 0.2, 'y': 0.3, 'label': 'Local Btn', 'sheet': ''}],
        }
        remote_manifest = {
            **local_manifest,
            'markers': [{'page': 1, 'x': 0.8, 'y': 0.7, 'label': 'Remote Btn', 'sheet': ''}],
        }
        manifest_ref = write_content(json.dumps(local_manifest, ensure_ascii=False).encode('utf-8'), 'json')
        rebase_op_id = str(uuid4())
        op_rebase = PendingOperation.objects.create(
            entity=plan.cloud_key,
            kind='project',
            state='uploading',
            payload={
                'saved_id': saved.pk,
                'saved_at': saved.saved_at.isoformat(),
                'plan_id': plan.pk,
                'kind': 'pdf',
                'name': plan.name,
                'content': '',
                'snapshot_format': 'manifest_v1',
                'manifest_ref': manifest_ref,
                'workbook_ref': wb_ref,
                'workbook_sha256': hashlib.sha256(wb_bytes).hexdigest(),
                'source_name': plan.source.name,
                'source_size': len(pdf_bytes),
                'pages': [{'width': 600, 'height': 800}],
                'base_revision': 'rev_3',
                'base_metadata_revision': 'meta_old',
                'cloud_operation_id': rebase_op_id,
                'company_id': session['user']['company_id'],
                'principal_id': session['user']['principal_id'],
            },
        )
        fake_client = mock.Mock()
        fake_client.request.return_value = {
            'id': 'drive_pdf_1',
            'projectKey': plan.cloud_key,
            'revision': 'rev_3',  # SAME revision!
            'metadata_revision': 'meta_new',  # DIFFERENT metadata_revision!
            'can_edit': True,
            'source_md5': pdf_md5,
            'source_size': len(pdf_bytes),
        }
        fake_update = {
            'manifest': remote_manifest,
            'source_bytes': None,
            'book_bytes': wb_bytes,
            'edge_sheet_hashes': None,
            'source_md5': pdf_md5,
            'source_size': len(pdf_bytes),
            'workbook_md5': hashlib.md5(wb_bytes).hexdigest(),
        }
        with mock.patch.object(sync, 'fetch_project_update', return_value=fake_update):
            rebased = publication._try_rebase_project_operation(op_rebase, work, fake_client, 'default', lambda *_: None)
        assert rebased is True, 'metadata_only remote drift must trigger auto-rebase even when revision is identical'
        op_rebase.refresh_from_db()
        assert op_rebase.payload['base_metadata_revision'] == 'meta_new'
        assert op_rebase.payload['cloud_operation_id'] != rebase_op_id
        assert op_rebase.payload['supersedes_operation_id'] == rebase_op_id
        labels = {m.label for m in plan.markers.all()}
        assert labels == {'Local Btn', 'Remote Btn'}, f'Expected both buttons merged, got {labels}'
        print('[OK] metadata-only auto-rebase preserves both buttons and rotates operation ID')

        # 3. merge_project_conflict handles two new buttons colliding on same auto-generated sheet name
        base_wb = make_workbook_bytes('Hoja1', 'base')
        from mobileApp.xlsx_package import append_sheet, sheet_names
        local_wb, _ = append_sheet(base_wb, make_workbook_bytes('Botón 5', 'local-data'), 'Botón 5', requested='Botón 5')
        remote_wb, _ = append_sheet(base_wb, make_workbook_bytes('Botón 5', 'remote-data'), 'Botón 5', requested='Botón 5')
        base_snap = sync.manifest_sync_snapshot({'name': 'P', 'sectors': [], 'display_settings': {}, 'markers': []}, sheet_hashes={})
        m_local = {
            'name': 'P', 'sectors': [], 'display_settings': {}, 'workbook': 'w1',
            'workbooks': [{'key': 'w1', 'name': 'libro.xlsx'}],
            'sheets': [
                {'name': 'Hoja1', 'is_listing': False, 'is_primary': False, 'is_protected': False, 'listing_order': 0},
                {'name': 'Botón 5', 'is_listing': False, 'is_primary': False, 'is_protected': False, 'listing_order': 0},
            ],
            'markers': [{'page': 1, 'x': 0.1, 'y': 0.2, 'label': 'Local 5', 'sheet': 'Botón 5'}],
        }
        m_remote = {
            **m_local,
            'markers': [{'page': 1, 'x': 0.9, 'y': 0.8, 'label': 'Remote 5', 'sheet': 'Botón 5'}],
        }
        merged_res = sync.merge_project_conflict(base_snap, m_local, local_wb, m_remote, remote_wb)
        assert merged_res is not None, 'Colliding auto-generated sheet names must merge instead of failing'
        merged_m, merged_wb = merged_res
        merged_labels = sorted(m['label'] for m in merged_m['markers'])
        merged_sheets = [m['sheet'] for m in merged_m['markers']]
        assert merged_labels == ['Local 5', 'Remote 5']
        assert len(set(merged_sheets)) == 2, f'Each button must get its own distinct sheet, got {merged_sheets}'
        assert set(merged_sheets).issubset(set(sheet_names(merged_wb)))
        print('[OK] merge_project_conflict splits colliding auto-generated sheet names cleanly')

        # 4. inbox.delivery_events resolves review-sub events by report_pk and parses 'Z' timestamps cleanly
        snapshot = {
            'items': [{
                'pk': 501,
                'kind': 'confirmed',
                'day': '2026-12-28',
                'last_maintenance': '2026-12-28',
                'due_date': '2027-01-28',
                'plan_name': 'Motores.pdf',
                'button_name': 'M1',
                'responsible_name': 'Vicente',
                'message': '',
                'latest': {'title': 'Listo', 'description': 'Todo bien', 'performed_on': '2026-12-28', 'used_parts': []},
            }],
            'reviews': [
                {
                    'pk': 88, 'maintenance_key': str(uuid4()), 'title': 'Mant 88', 'description': 'OK',
                    'plan_name': 'Motores.pdf', 'button_name': 'M1', 'responsible_name': 'Vicente',
                    'created_at': '2026-12-28T15:00:00Z', 'drive_images': [], 'active_parts': [],
                },
                {
                    'pk': 99, 'maintenance_key': str(uuid4()), 'title': 'Mant 99', 'description': 'OK 2',
                    'plan_name': 'Motores.pdf', 'button_name': 'M2', 'responsible_name': 'Ana',
                    'created_at': '2026-12-28T16:00:00Z', 'drive_images': [], 'active_parts': [],
                },
            ],
            'events': [
                {'id': 'review-sub:99:2026-11-28:2026-12-28', 'kind': 'review', 'report_pk': 99},
                {'id': '501:confirmed:2026-12-28:2026-12-28:2027-01-28:20261228103000123456', 'kind': 'confirmed'},
                {'id': 'review-sub:88:2026-11-28:2026-12-28', 'kind': 'review', 'report_pk': 88},
            ],
        }
        events = list(inbox.delivery_events(snapshot))
        assert len(events) == 3
        assert 'Mant 99' in events[0]['body'], f'Expected report 99 matched by report_pk, got {events[0]}'
        assert events[1]['kind'] == 'confirmed' and 'M1' in events[1]['body']
        assert 'Mant 88' in events[2]['body'], f'Expected report 88 matched by report_pk, got {events[2]}'
        print('[OK] inbox.delivery_events resolves review_pk out-of-order and parses Z timestamps')

        # 5. publication.py surfaces real 409 detail verbatim (never wraps into "Otro usuario...")
        op_409 = PendingOperation.objects.create(
            entity='notice:999',
            kind='maintenance',
            state='pending',
            payload={
                'notice_id': 999,
                'title': 'Prueba',
                'description': '',
                'images': [],
                'used_parts': [],
                'company_id': session['user']['company_id'],
                'principal_id': session['user']['principal_id'],
            },
        )
        with mock.patch.object(inbox, 'send_report', side_effect=CloudError('Ya hay un informe pendiente de revisión para esta mantención.', 409)):
            publication._synchronize(work, only_ids=[op_409.pk])
        op_409.refresh_from_db()
        assert op_409.state == 'conflict'
        assert op_409.error == 'Ya hay un informe pendiente de revisión para esta mantención.', op_409.error
        assert 'Otro usuario' not in op_409.error
        print('[OK] publication preserves real 409 message without false Otro usuario wrapper')

        # 6. sync.merge_project_conflict merges duplicate keys, distinct sectors, display keys, and marker fields
        sec_a = {'id': 'sec-a', 'name': 'A', 'points': [[0.1, 0.1], [0.2, 0.1], [0.2, 0.2]]}
        sec_b = {'id': 'sec-b', 'name': 'B', 'points': [[0.5, 0.5], [0.6, 0.5], [0.6, 0.6]]}
        base_m_doc = {
            'name': 'Granular',
            'sectors': [sec_a, sec_b],
            'display_settings': {'zoom': 1, 'show_labels': True},
            'workbook': 'w1',
            'workbooks': [{'key': 'w1', 'name': 'libro.xlsx'}],
            'sheets': [{'name': 'Hoja1', 'is_listing': False, 'is_primary': False, 'is_protected': False, 'listing_order': 0}],
            'markers': [
                {'page': 1, 'x': 0.1, 'y': 0.1, 'label': 'Btn 1', 'sheet': '', 'maintenance_key': '11111111-1111-4111-8111-111111111111'},
                {'page': 1, 'x': 0.2, 'y': 0.2, 'label': 'Dup', 'sheet': ''},
                {'page': 1, 'x': 0.2, 'y': 0.2, 'label': 'Dup', 'sheet': ''},
            ],
        }
        base_snap_g = sync.manifest_sync_snapshot(base_m_doc, sheet_hashes={})
        local_m_g = {
            **base_m_doc,
            'sectors': [{**sec_a, 'name': 'A-local'}, sec_b],
            'display_settings': {'zoom': 2, 'show_labels': True},
            'markers': [
                {**base_m_doc['markers'][0], 'x': 0.35, 'y': 0.45},
                {'page': 1, 'x': 0.2, 'y': 0.2, 'label': 'Dup', 'sheet': ''},
                {'page': 1, 'x': 0.2, 'y': 0.2, 'label': 'Dup', 'sheet': ''},
            ],
        }
        remote_m_g = {
            **base_m_doc,
            'sectors': [sec_a, {**sec_b, 'name': 'B-remote'}],
            'display_settings': {'zoom': 1, 'show_labels': False},
            'markers': [
                {**base_m_doc['markers'][0], 'label': 'Btn 1 remoto'},
                {'page': 1, 'x': 0.2, 'y': 0.2, 'label': 'Dup', 'sheet': ''},
                {'page': 1, 'x': 0.2, 'y': 0.2, 'label': 'Dup', 'sheet': ''},
                {'page': 1, 'x': 0.8, 'y': 0.8, 'label': 'Remoto nuevo', 'sheet': ''},
            ],
        }
        merged_g = sync.merge_project_conflict(base_snap_g, local_m_g, base_wb, remote_m_g, base_wb)
        assert merged_g is not None, 'Granular non-overlapping edits must 3-way merge cleanly'
        gm, _ = merged_g
        assert {s['id']: s['name'] for s in gm['sectors']} == {'sec-a': 'A-local', 'sec-b': 'B-remote'}
        assert gm['display_settings'] == {'zoom': 2, 'show_labels': False}
        btn1 = next(m for m in gm['markers'] if m.get('maintenance_key') == '11111111-1111-4111-8111-111111111111')
        assert btn1['x'] == 0.35 and btn1['y'] == 0.45 and btn1['label'] == 'Btn 1 remoto'
        assert any(m['label'] == 'Remoto nuevo' for m in gm['markers'])
        # Same field modified differently must still return None (true conflict)
        conflict_remote = {
            **remote_m_g,
            'markers': [{**base_m_doc['markers'][0], 'x': 0.99}, *remote_m_g['markers'][1:]],
        }
        assert sync.merge_project_conflict(base_snap_g, local_m_g, base_wb, conflict_remote, base_wb) is None
        print('[OK] sync.merge_project_conflict merges duplicates, sectors, display keys, and marker fields')

        # 7. workbook_save rebases without X-Live-Plan and allows structural ops when sheet exists
        from django.test import RequestFactory
        from mobileApp.pdf_views import workbook_save
        rf = RequestFactory()
        wb_reb = WorkbookDocument.objects.create(name='reb.xlsx', content=make_workbook_bytes('Hoja1', 'A'), plan_mode='template', updated_by=owner)
        req1 = rf.post(
            f'/api/pdf/workbooks/{wb_reb.pk}/save/',
            data=json.dumps({'revision': wb_reb.revision, 'sheet': 'Hoja1', 'edits': [{'sheet': 'Hoja1', 'row': 1, 'col': 1, 'value': 'B', 'previous': 'A'}]}),
            content_type='application/json',
        )
        req1.user = owner
        assert workbook_save(req1, workbook_id=wb_reb.pk).status_code == 200
        # Stale revision WITHOUT X-Live-Plan rebases cell edit cleanly
        req2 = rf.post(
            f'/api/pdf/workbooks/{wb_reb.pk}/save/',
            data=json.dumps({'revision': 1, 'sheet': 'Hoja1', 'edits': [{'sheet': 'Hoja1', 'row': 1, 'col': 1, 'value': 'C', 'previous': 'B'}]}),
            content_type='application/json',
        )
        req2.user = owner
        res2 = workbook_save(req2, workbook_id=wb_reb.pk)
        assert res2.status_code == 200, res2.content
        # Stale revision with structural op targeting existing sheet rebases cleanly
        req3 = rf.post(
            f'/api/pdf/workbooks/{wb_reb.pk}/save/',
            data=json.dumps({'revision': 1, 'sheet': 'Hoja1', 'edits': [], 'operations': [{'type': 'insert_row', 'sheet': 'Hoja1', 'index': 2}]}),
            content_type='application/json',
        )
        req3.user = owner
        res3 = workbook_save(req3, workbook_id=wb_reb.pk)
        assert res3.status_code == 200, res3.content
        # Genuine same-cell conflict still returns 409
        req4 = rf.post(
            f'/api/pdf/workbooks/{wb_reb.pk}/save/',
            data=json.dumps({'revision': 1, 'sheet': 'Hoja1', 'edits': [{'sheet': 'Hoja1', 'row': 1, 'col': 1, 'value': 'Z', 'previous': 'WRONG'}]}),
            content_type='application/json',
        )
        req4.user = owner
        assert workbook_save(req4, workbook_id=wb_reb.pk).status_code == 409
        print('[OK] workbook_save rebases without X-Live-Plan and catches real same-cell conflicts')
    finally:
        connections.close_all()
