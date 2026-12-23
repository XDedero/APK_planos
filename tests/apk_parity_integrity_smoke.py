"""Functional & integrity checks for shared PDF cache, Drive source fallback, and tombstone purge."""
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'android_runtime.settings')
os.environ.setdefault('PLANOS_ANDROID_SECRET', 'test-secret-key-for-parity-smoke-1234567890')

with tempfile.TemporaryDirectory(prefix='apk-parity-smoke-', ignore_cleanup_errors=True) as tmp:
    data_root = Path(tmp)
    os.environ['PLANOS_ANDROID_DATA'] = str(data_root)

    import django
    django.setup()

    from android_runtime import engine, pdf_cache, views, cloud
    from mobileApp.models import PdfPlan, SavedProject
    from mobileApp.project_service import open_plan_source
    from android_runtime.models import PendingOperation, RemoteReference
    from django.contrib.auth import get_user_model
    from django.core.exceptions import ValidationError
    from django.db import connections

    try:
        engine.data_root = data_root
        session_a = {
            'user': {
                'company_id': '11111111-1111-4111-8111-111111111111',
                'principal_id': 'owner:1',
                'username': 'owner_a',
                'role': 'administrator',
                'primary_administrator': True,
                'rut': '11111111-1',
                'company_name': 'Alpha',
            },
        }
        session_b = {
            'user': {
                'company_id': '11111111-1111-4111-8111-111111111111',
                'principal_id': 'member:2',
                'username': 'worker_b',
                'role': 'worker',
                'primary_administrator': False,
                'rut': '22222222-2',
                'company_name': 'Alpha',
            },
        }
        comp_a = '11111111-1111-4111-8111-111111111111'
        comp_b = '22222222-2222-4222-8222-222222222222'

        sample_pdf = b'%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n'
        sample_md5 = hashlib.md5(sample_pdf).hexdigest()
        drive_id = 'drive_pdf_shared_001'

        # 1. Shared PDF binary cache across two sessions of same company, isolated across companies.
        stored = pdf_cache.put_cached_pdf(comp_a, drive_id, sample_pdf, md5=sample_md5, size=len(sample_pdf))
        assert stored is not None and stored.is_file()
        hit_b = pdf_cache.get_cached_pdf(comp_a, drive_id, expected_md5=sample_md5, expected_size=len(sample_pdf))
        assert hit_b is not None and hit_b.read_bytes() == sample_pdf
        miss_c = pdf_cache.get_cached_pdf(comp_b, drive_id, expected_md5=sample_md5, expected_size=len(sample_pdf))
        assert miss_c is None
        print('[OK] shared PDF cache hit across same company & isolated across companies')

        # 2. open_plan_source resolves source='' from shared cache (0 Drive downloads), then Drive fallback on cache miss.
        engine.activate(session_a)
        user_a = get_user_model().objects.get(username='owner_a')
        plan = PdfPlan.objects.create(
            name='Plano Compartido.pdf',
            source='',
            size=len(sample_pdf),
            imported_by=user_a,
            owner_username='owner_a',
            pages=[{'width': 600, 'height': 800}],
            cloud_key='project_shared_001',
            cloud_origin=drive_id,
        )
        with mock.patch.object(cloud, 'request', side_effect=AssertionError('Should use shared cache')):
            with open_plan_source('pdf', plan) as stream:
                assert stream.read() == sample_pdf

        # Evict cache -> should fall back to Drive download and repopulate cache.
        assert pdf_cache.evict_cached_pdf(comp_a, drive_id) is True
        calls = []

        def fake_drive_request(path, payload=None, *, output=None, **kwargs):
            calls.append(path)
            Path(output).write_bytes(sample_pdf)
            return {'ok': True}

        with mock.patch.object(cloud, 'request', side_effect=fake_drive_request):
            with open_plan_source('pdf', plan) as stream:
                assert stream.read() == sample_pdf
        assert calls == ['/files/' + drive_id]
        assert pdf_cache.get_cached_pdf(comp_a, drive_id) is not None

        # 404 from Drive -> ValidationError; 503 from Drive -> OSError.
        pdf_cache.evict_cached_pdf(comp_a, drive_id)
        with mock.patch.object(cloud, 'request', side_effect=cloud.CloudError('No encontrado', 404)):
            try:
                open_plan_source('pdf', plan)
                raise AssertionError('Expected ValidationError on 404')
            except ValidationError:
                pass
        with mock.patch.object(cloud, 'request', side_effect=cloud.CloudError('Offline', 503)):
            try:
                open_plan_source('pdf', plan)
                raise AssertionError('Expected OSError on 503')
            except OSError:
                pass
        print('[OK] open_plan_source uses shared cache, Drive fallback, and maps 404/503 properly')

        # 3. _purge_tombstoned_local_plans deletes only clean tombstoned plans, protects uploading/conflict/error/dirty/live/saved-error, and preserves their cache.
        from mobileApp.models import LivePlanState
        pdf_cache.put_cached_pdf(comp_a, drive_id, sample_pdf, md5=sample_md5, size=len(sample_pdf))
        keep_plan = PdfPlan.objects.create(
            name='Plano Vivo.pdf',
            source='',
            size=10,
            imported_by=user_a,
            owner_username='owner_a',
            pages=[{'width': 600, 'height': 800}],
            cloud_key='project_keep_002',
            cloud_origin='drive_keep_002',
        )
        busy_plan = PdfPlan.objects.create(
            name='Plano Subiendo.pdf',
            source='',
            size=10,
            imported_by=user_a,
            owner_username='owner_a',
            pages=[{'width': 600, 'height': 800}],
            cloud_key='project_busy_003',
            cloud_origin='drive_busy_003',
        )
        conflict_plan = PdfPlan.objects.create(
            name='Plano Conflicto.pdf',
            source='',
            size=len(sample_pdf),
            imported_by=user_a,
            owner_username='owner_a',
            pages=[{'width': 600, 'height': 800}],
            cloud_key='project_conflict_004',
            cloud_origin='drive_conflict_004',
        )
        error_op_plan = PdfPlan.objects.create(
            name='Plano ErrorOp.pdf',
            source='',
            size=len(sample_pdf),
            imported_by=user_a,
            owner_username='owner_a',
            pages=[{'width': 600, 'height': 800}],
            cloud_key='project_error_005',
            cloud_origin='drive_error_005',
        )
        dirty_parent = PdfPlan.objects.create(
            name='Plano Borrador.pdf',
            source='',
            size=10,
            imported_by=user_a,
            owner_username='owner_a',
            pages=[{'width': 600, 'height': 800}],
            cloud_key='project_dirty_006',
            cloud_origin='drive_dirty_006',
        )
        PdfPlan.objects.create(
            name='Plano Borrador.pdf',
            source='',
            size=10,
            imported_by=user_a,
            owner_username='owner_a',
            pages=[{'width': 600, 'height': 800}],
            cloud_key='project_dirty_006_draft',
            draft_of=dirty_parent,
            draft_user=user_a,
            draft_dirty=True,
        )
        live_plan = PdfPlan.objects.create(
            name='Plano Live.pdf',
            source='',
            size=10,
            imported_by=user_a,
            owner_username='owner_a',
            pages=[{'width': 600, 'height': 800}],
            cloud_key='project_live_007',
            cloud_origin='drive_live_007',
        )
        LivePlanState.objects.create(pdf_plan=live_plan, revision=2, archived_revision=1, editor=user_a)
        saved_err_plan = PdfPlan.objects.create(
            name='Plano SavedErr.pdf',
            source='',
            size=10,
            imported_by=user_a,
            owner_username='owner_a',
            pages=[{'width': 600, 'height': 800}],
            cloud_key='project_savederr_008',
            cloud_origin='drive_savederr_008',
        )
        SavedProject.objects.create(
            name='Plano SavedErr.pdf',
            pdf_plan=saved_err_plan,
            content=b'zip',
            saved_by=user_a,
            cloud_status='error',
        )
        pdf_cache.put_cached_pdf(comp_a, 'drive_conflict_004', sample_pdf, md5=sample_md5, size=len(sample_pdf))
        pdf_cache.put_cached_pdf(comp_a, 'drive_error_005', sample_pdf, md5=sample_md5, size=len(sample_pdf))
        PendingOperation.objects.create(entity='project_busy_003', kind='project', state='uploading', payload={})
        PendingOperation.objects.create(entity='project_conflict_004', kind='project', state='conflict', payload={})
        PendingOperation.objects.create(entity='project_error_005', kind='project', state='error', payload={})
        RemoteReference.objects.create(project_key='project_shared_001', revision='r1', metadata={})
        RemoteReference.objects.create(project_key='project_keep_002', revision='r2', metadata={})
        RemoteReference.objects.create(project_key='project_busy_003', revision='r3', metadata={})
        RemoteReference.objects.create(project_key='project_conflict_004', revision='r4', metadata={})
        RemoteReference.objects.create(project_key='project_error_005', revision='r5', metadata={})
        RemoteReference.objects.create(project_key='project_dirty_006', revision='r6', metadata={})
        RemoteReference.objects.create(project_key='project_live_007', revision='r7', metadata={})
        RemoteReference.objects.create(project_key='project_savederr_008', revision='r8', metadata={})

        purged = views._purge_tombstoned_local_plans([
            {'cloud_key': 'project_shared_001', 'cloud_origin': drive_id},
            {'cloud_key': 'project_busy_003', 'cloud_origin': 'drive_busy_003'},
            {'cloud_key': 'project_conflict_004', 'cloud_origin': 'drive_conflict_004'},
            {'cloud_key': 'project_error_005', 'cloud_origin': 'drive_error_005'},
            {'cloud_key': 'project_dirty_006', 'cloud_origin': 'drive_dirty_006'},
            {'cloud_key': 'project_live_007', 'cloud_origin': 'drive_live_007'},
            {'cloud_key': 'project_savederr_008', 'cloud_origin': 'drive_savederr_008'},
        ])
        assert purged == [plan.pk]
        assert not PdfPlan.objects.filter(pk=plan.pk).exists()
        for surviving in (keep_plan, busy_plan, conflict_plan, error_op_plan, dirty_parent, live_plan, saved_err_plan):
            assert PdfPlan.objects.filter(pk=surviving.pk).exists()
        assert not RemoteReference.objects.filter(pk='project_shared_001').exists()
        for surviving_key in ('project_keep_002', 'project_busy_003', 'project_conflict_004', 'project_error_005', 'project_dirty_006', 'project_live_007', 'project_savederr_008'):
            assert RemoteReference.objects.filter(pk=surviving_key).exists()
        assert pdf_cache.get_cached_pdf(comp_a, drive_id) is None
        assert pdf_cache.get_cached_pdf(comp_a, 'drive_conflict_004') is not None
        assert pdf_cache.get_cached_pdf(comp_a, 'drive_error_005') is not None
        print('[OK] _purge_tombstoned_local_plans removes only clean tombstoned rows & protects uploading/conflict/error/dirty/live/saved-error plans and cache')

        # Switch to session B and confirm separate SQLite while sharing PDF cache.
        pdf_cache.put_cached_pdf(comp_a, 'drive_cross_004', sample_pdf, md5=sample_md5, size=len(sample_pdf))
        engine.activate(session_b)
        assert pdf_cache.get_cached_pdf(comp_a, 'drive_cross_004') is not None
        assert not PdfPlan.objects.filter(cloud_key='project_keep_002').exists()
        print('[OK] cross-session cache shared while per-user DB remains isolated')

        # 4. cloud_projects(modal=1) purges clean old synced plans absent from remote /projects
        # while protecting unsynced/error plans and plans imported or saved within the 15s grace window.
        from datetime import timedelta
        from django.test import RequestFactory
        from django.utils import timezone

        engine.activate(session_a)
        views.invalidate_cloud_cache()
        old_ts = timezone.now() - timedelta(seconds=60)
        now_ts = timezone.now()

        modal_old_gone = PdfPlan.objects.create(
            name='Modal Old Gone.pdf', source='', size=10, imported_by=user_a, owner_username='owner_a',
            pages=[{'width': 600, 'height': 800}], cloud_key='project_modal_gone', cloud_origin='drive_modal_gone',
        )
        PdfPlan.objects.filter(pk=modal_old_gone.pk).update(imported_at=old_ts)

        modal_recent_import = PdfPlan.objects.create(
            name='Modal Recent Import.pdf', source='', size=10, imported_by=user_a, owner_username='owner_a',
            pages=[{'width': 600, 'height': 800}], cloud_key='project_modal_recent_imp', cloud_origin='drive_modal_recent_imp',
        )
        PdfPlan.objects.filter(pk=modal_recent_import.pk).update(imported_at=now_ts)

        modal_recent_saved = PdfPlan.objects.create(
            name='Modal Recent Saved.pdf', source='', size=10, imported_by=user_a, owner_username='owner_a',
            pages=[{'width': 600, 'height': 800}], cloud_key='project_modal_recent_sav', cloud_origin='drive_modal_recent_sav',
        )
        PdfPlan.objects.filter(pk=modal_recent_saved.pk).update(imported_at=old_ts)
        recent_sp = SavedProject.objects.create(
            name='Modal Recent Saved.pdf', pdf_plan=modal_recent_saved, content=b'zip',
            saved_by=user_a, cloud_status='synced',
        )
        SavedProject.objects.filter(pk=recent_sp.pk).update(saved_at=now_ts)

        modal_err_gone = PdfPlan.objects.create(
            name='Modal Error Gone.pdf', source='', size=10, imported_by=user_a, owner_username='owner_a',
            pages=[{'width': 600, 'height': 800}], cloud_key='project_modal_err', cloud_origin='drive_modal_err',
        )
        PdfPlan.objects.filter(pk=modal_err_gone.pk).update(imported_at=old_ts)
        PendingOperation.objects.create(entity='project_modal_err', kind='project', state='error', payload={})

        modal_alive = PdfPlan.objects.create(
            name='Modal Alive.pdf', source='', size=10, imported_by=user_a, owner_username='owner_a',
            pages=[{'width': 600, 'height': 800}], cloud_key='project_modal_alive', cloud_origin='drive_modal_alive',
        )
        PdfPlan.objects.filter(pk=modal_alive.pk).update(imported_at=old_ts)

        req = RequestFactory().get('/api/projects/cloud/?modal=1')
        req.user = user_a
        remote_payload = {
            'projects': [{
                'id': 'drive_modal_alive',
                'projectKey': 'project_modal_alive',
                'name': 'Modal Alive.pdf',
                'date': now_ts.isoformat(),
                'source': 'drive_modal_alive',
                'workbook': 'wb_modal_alive',
                'size': 10,
            }],
            'deleted': [],
            'can_delete_plans': True,
            'catalog_revision': 'rev-modal',
        }
        with mock.patch.object(cloud, 'request', return_value=remote_payload) as mock_remote:
            resp = views.cloud_projects(req)
        assert resp.status_code == 200
        mock_remote.assert_called_once_with('/projects')
        payload = json.loads(resp.content)
        assert modal_old_gone.pk in payload['purged_local_ids']
        assert not PdfPlan.objects.filter(pk=modal_old_gone.pk).exists()
        for survivor in (modal_recent_import, modal_recent_saved, modal_err_gone, modal_alive):
            assert PdfPlan.objects.filter(pk=survivor.pk).exists(), f'Expected {survivor.name} to survive modal purge'
        print('[OK] cloud_projects(modal=1) purges stale deleted plans while guarding recent imports/saves and unsynced errors')
    finally:
        engine.activate(None)
        connections.close_all()
print('ALL APK PARITY INTEGRITY CHECKS PASSED')
