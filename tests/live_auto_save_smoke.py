"""Verification of optional live auto-save, idempotent live edits, coalesced uploads, in-place remote sync, and sheet cache check."""
import contextlib
import io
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


def make_pdf_bytes():
    from pypdf import PdfWriter
    writer = PdfWriter()
    writer.add_blank_page(width=400, height=500)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def make_workbook_bytes(label='Inicial'):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = 'Motor 1'
    ws['A1'] = 'Dato'
    ws['B1'] = label
    ls = wb.create_sheet('Listado')
    ls['A1'] = 'Item'
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


with tempfile.TemporaryDirectory(prefix='planos-live-autosave-', ignore_cleanup_errors=True) as directory, contextlib.ExitStack() as cleanup:
    engine.initialize(directory, json.dumps({'apiBase': 'https://test.supabase.co/functions/v1/mobile-api'}))
    from django.contrib.auth import get_user_model
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.db import connections
    from django.test import RequestFactory
    from mobileApp.models import Company, LivePlanState, PdfMarker, PdfPlan, SavedProject
    from mobileApp.pdf_views import workbook_save
    from mobileApp.plan_workbook import _cached_sheet_names
    from mobileApp.project_service import export_project, import_downloaded_project
    from mobileApp.project_views import persist_project
    from android_runtime import hooks as android_hooks, views as android_views
    from android_runtime.models import PendingOperation, RemoteReference
    cleanup.callback(connections.close_all)

    company_id = str(uuid4())
    owner_identity = {
        'principal_id': 'owner:1', 'company_id': company_id, 'username': 'company_owner',
        'rut': '12345678-5', 'first_name': 'Luis', 'last_name': 'Dueño', 'role': 'administrator',
        'primary_administrator': True, 'company_name': 'Empresa Live', 'base_color': '#123456',
    }
    engine.activate({'user': owner_identity, 'access_token': 'tok-owner', 'offline_until': time.time() + 86400})
    engine.resource('/')

    User = get_user_model()
    Company.objects.update_or_create(pk=company_id, defaults={'name': 'Empresa Live', 'slug': 'emp-live', 'status': 'pending_storage', 'drive_ready': True})
    owner = User.objects.get(username='company_owner')

    book_bytes = make_workbook_bytes('Valor 1')
    manifest = {
        'format': 'motor-plan-project',
        'version': 3,
        'kind': 'pdf',
        'name': 'Planta Live',
        'source': 'plan/source.pdf',
        'workbook': 'book1',
        'workbook_mode': 'imported',
        'listing': 'book1',
        'display_settings': {},
        'sectors': [{'id': str(uuid4()), 'name': 'Norte', 'page': 1, 'shape': 'rectangle', 'x': 10, 'y': 10, 'width': 100, 'height': 100, 'rotation': 0, 'color': '#2563eb', 'created_by': 'company_owner'}],
        'workbooks': [{'key': 'book1', 'path': 'workbooks/book1.xlsx', 'name': 'datos.xlsx'}],
        'sheets': [
            {'name': 'Motor 1', 'is_listing': False, 'is_primary': False, 'listing_order': 0, 'is_protected': False},
            {'name': 'Listado', 'is_listing': True, 'is_primary': True, 'listing_order': 1, 'is_protected': True},
        ],
        'markers': [
            {'page': 1, 'x': 0.2, 'y': 0.2, 'label': 'Bomba 1', 'sheet': 'Motor 1', 'workbook': 'book1'},
        ],
    }
    pdf_bytes = make_pdf_bytes()
    kind, plan = import_downloaded_project(manifest, pdf_bytes, book_bytes, owner, restore_maintenance=True)
    assert kind == 'pdf'
    plan.cloud_origin = 'drive_pdf_live_1'
    plan.save(update_fields=['cloud_origin'])
    original_plan_pk = plan.pk
    original_doc_pk = plan.workbook.pk
    original_marker_pk = plan.markers.first().pk

    # 1. Verify _cached_sheet_names (9872a1c) detects missing file on storage and evicts cache.
    ref = plan.workbook.__dict__['content']
    sheets_cached = _cached_sheet_names(plan.workbook)
    assert sheets_cached == ('Motor 1', 'Listado'), sheets_cached
    from django.core.files.storage import default_storage
    default_storage.delete(ref)
    missing_failed = False
    try:
        _cached_sheet_names(plan.workbook)
    except OSError:
        missing_failed = True
    assert missing_failed, 'Expected OSError when cached workbook file is missing from storage'
    # Restore workbook bytes for remaining checks.
    plan.workbook.__class__.objects.filter(pk=plan.workbook.pk).update(content=book_bytes)
    plan.workbook.refresh_from_db()

    # 2. Activate auto_save via toggle_auto_save (Android wrapper hitting mocked cloud).
    rf = RequestFactory()
    with patch('android_runtime.cloud.request', return_value={'auto_save': True}):
        req_on = rf.post(f'/api/projects/pdf/{plan.pk}/auto-save/', data=json.dumps({'auto_save': True}), content_type='application/json')
        req_on.user = owner
        res_on = android_views.toggle_auto_save(req_on, 'pdf', plan.pk)
    assert res_on.status_code == 200, res_on.content
    plan.refresh_from_db()
    assert plan.auto_save is True
    assert json.loads(res_on.content)['plan']['auto_save'] is True

    # 3. Perform live workbook edit with X-Live-Plan / X-Live-Token + idempotent replay + rebase + conflict.
    doc = plan.workbook
    live_token = str(uuid4())
    edit_payload = {
        'revision': doc.revision,
        'sheet': 'Motor 1',
        'edits': [{'sheet': 'Motor 1', 'row': 1, 'col': 2, 'value': 'Valor 2', 'previous': 'Valor 1'}],
    }
    req_edit = rf.post(
        f'/api/pdf/workbooks/{doc.pk}/save/',
        data=json.dumps(edit_payload),
        content_type='application/json',
        HTTP_X_LIVE_PLAN=f'pdf/{plan.cloud_key}',
        HTTP_X_LIVE_TOKEN=live_token,
    )
    req_edit.user = owner
    res_edit = workbook_save(req_edit, workbook_id=doc.pk)
    assert res_edit.status_code == 200, res_edit.content
    assert res_edit['X-Live-Applied'] == live_token

    # Replay same X-Live-Token -> already_applied without error
    req_replay = rf.post(
        f'/api/pdf/workbooks/{doc.pk}/save/',
        data=json.dumps(edit_payload),
        content_type='application/json',
        HTTP_X_LIVE_PLAN=f'pdf/{plan.cloud_key}',
        HTTP_X_LIVE_TOKEN=live_token,
    )
    req_replay.user = owner
    res_replay = workbook_save(req_replay, workbook_id=doc.pk)
    assert res_replay.status_code == 200
    assert json.loads(res_replay.content).get('already_applied') is True

    # Stale revision with valid previous -> rebase succeeds
    doc.refresh_from_db()
    req_rebase = rf.post(
        f'/api/pdf/workbooks/{doc.pk}/save/',
        data=json.dumps({
            'revision': doc.revision - 1,
            'sheet': 'Motor 1',
            'edits': [{'sheet': 'Motor 1', 'row': 1, 'col': 2, 'value': 'Valor 3', 'previous': 'Valor 2'}],
        }),
        content_type='application/json',
        HTTP_X_LIVE_PLAN=f'pdf/{plan.cloud_key}',
        HTTP_X_LIVE_TOKEN=str(uuid4()),
    )
    req_rebase.user = owner
    res_rebase = workbook_save(req_rebase, workbook_id=doc.pk)
    assert res_rebase.status_code == 200, res_rebase.content

    # Conflicting previous -> 409
    req_conflict = rf.post(
        f'/api/pdf/workbooks/{doc.pk}/save/',
        data=json.dumps({
            'revision': doc.revision - 1,
            'sheet': 'Motor 1',
            'edits': [{'sheet': 'Motor 1', 'row': 1, 'col': 2, 'value': 'Valor X', 'previous': 'Obsol'}],
        }),
        content_type='application/json',
        HTTP_X_LIVE_PLAN=f'pdf/{plan.cloud_key}',
        HTTP_X_LIVE_TOKEN=str(uuid4()),
    )
    req_conflict.user = owner
    res_conflict = workbook_save(req_conflict, workbook_id=doc.pk)
    assert res_conflict.status_code == 409

    # 4. Coalescing PendingOperation on live SavedProject saves.
    android_hooks.cancel_live_backup(plan)
    PendingOperation.objects.filter(entity=plan.cloud_key).delete()
    persist_project('pdf', plan, owner, live=True)
    persist_project('pdf', plan, owner, live=True)
    assert PendingOperation.objects.filter(entity=plan.cloud_key, kind='project', state='pending').count() == 1
    PendingOperation.objects.filter(entity=plan.cloud_key).update(state='done')
    with patch('android_runtime.cloud.request', return_value={
        'projectKey': plan.cloud_key, 'kind': 'pdf', 'revision': 'new-cloud-content',
    }) as remote:
        reopened = engine.dispatch(json.dumps({'method': 'POST', 'url': '/api/projects/cloud/drive_pdf_live_1/open/'}))
        assert json.loads(reopened)['status'] == 200, reopened
        assert json.loads(json.loads(reopened)['text'])['plan']['id'] == plan.pk
        remote.assert_called_once()

    # 5. Polling /changes/ returns 200 then 204 when since matches.
    req_changes_1 = rf.get(f'/api/projects/pdf/{plan.pk}/changes/')
    req_changes_1.user = owner
    with patch('android_runtime.views._schedule_remote_live_poll'):
        res_changes_1 = android_views.live_plan_changes(req_changes_1, 'pdf', plan.pk)
    assert res_changes_1.status_code == 200
    payload_changes = json.loads(res_changes_1.content)
    rev = payload_changes['revision']
    req_changes_2 = rf.get(f'/api/projects/pdf/{plan.pk}/changes/?since={rev}')
    req_changes_2.user = owner
    with patch('android_runtime.views._schedule_remote_live_poll'):
        res_changes_2 = android_views.live_plan_changes(req_changes_2, 'pdf', plan.pk)
    assert res_changes_2.status_code == 204

    # Polling more frequently than the backup delay must keep the original timer.
    state = LivePlanState.objects.get(pdf_plan=plan)
    key = android_hooks._live_timer_key(state.pk)
    android_hooks.cancel_live_backup(plan)
    with patch('android_runtime.hooks.threading.Timer') as timer:
        for _ in range(3):
            android_hooks.android_queue_backup(state.pk)
        timer.assert_called_once()
        android_hooks.cancel_live_backup(plan)
        assert key not in android_hooks._live_timers
    with patch('android_runtime.hooks.threading.Timer') as timer:
        engine.activate(engine.principal)
        timer.assert_called_once()
        timer.call_args.args[1]()
    state.refresh_from_db()
    assert state.revision == state.archived_revision
    assert PendingOperation.objects.filter(entity=plan.cloud_key, state='pending').exists()
    PendingOperation.objects.filter(entity=plan.cloud_key).update(state='done')

    # 6. Remote snapshot reconciliation keeps plan.pk, workbook.pk, and matched marker.pk intact.
    new_book = make_workbook_bytes('Remoto')
    remote_manifest = {
        **manifest,
        'auto_save': True,
        'markers': [
            {'page': 1, 'x': 0.25, 'y': 0.25, 'label': 'Bomba 1', 'sheet': 'Motor 1', 'workbook': 'book1'},
            {'page': 1, 'x': 0.6, 'y': 0.6, 'label': 'Bomba 2', 'sheet': 'Motor 1', 'workbook': 'book1'},
        ],
    }
    remote_item = {'id': 'drive_pdf_live_1', 'projectKey': plan.cloud_key, 'revision': 'rev-remote-2', 'auto_save': True, 'owner_username': 'company_owner'}
    android_views._apply_remote_live_snapshot(plan, remote_item, remote_manifest, pdf_bytes, new_book, owner, live_info={'revision': '1:5:x', 'content_revision': 'c2'})
    plan.refresh_from_db()
    assert plan.pk == original_plan_pk
    assert plan.workbook.pk == original_doc_pk
    assert plan.markers.count() == 2
    assert plan.markers.filter(pk=original_marker_pk).exists()
    ls_row = LivePlanState.objects.get(pdf_plan=plan)
    assert ls_row.revision == ls_row.archived_revision

    directory = engine.active_directory
    owner_session = engine.principal
    remote_mode = {'auto_save': False, 'revision': '0:6:x', 'content_revision': 'c2'}
    with patch('android_runtime.cloud.request', return_value=remote_mode) as remote:
        android_views._poll_remote_live_once(directory, plan.pk, plan.cloud_origin, plan.cloud_key)
        remote.assert_called_once()
    plan.refresh_from_db()
    assert not plan.auto_save
    assert RemoteReference.objects.get(pk=plan.cloud_key).metadata['live_revision'] == remote_mode['revision']

    def logout_during_remote_poll(*args, **kwargs):
        engine.activate(None)
        return {**remote_mode, 'auto_save': True, 'revision': '1:7:x'}

    with patch('android_runtime.cloud.request', side_effect=logout_during_remote_poll):
        android_views._poll_remote_live_once(directory, plan.pk, plan.cloud_origin, plan.cloud_key)
    assert not PdfPlan.objects.exists()
    engine.activate(owner_session)
    plan.refresh_from_db()
    assert not plan.auto_save
    assert RemoteReference.objects.get(pk=plan.cloud_key).metadata['live_revision'] == remote_mode['revision']

    # 7. Deactivate auto_save -> working draft created.
    with patch('android_runtime.cloud.request', return_value={**remote_mode, 'auto_save': True, 'revision': '1:7:x'}):
        android_views._poll_remote_live_once(directory, plan.pk, plan.cloud_origin, plan.cloud_key)
    plan.refresh_from_db()
    assert plan.auto_save
    with patch('android_runtime.cloud.request', return_value={'auto_save': False}):
        req_off = rf.post(f'/api/projects/pdf/{plan.pk}/auto-save/', data=json.dumps({'auto_save': False}), content_type='application/json')
        req_off.user = owner
        res_off = android_views.toggle_auto_save(req_off, 'pdf', plan.pk)
    assert res_off.status_code == 200
    plan.refresh_from_db()
    assert plan.auto_save is False
    assert PdfPlan.objects.filter(draft_of=plan, draft_user=owner).exists()

print('live_auto_save_smoke: OK')
