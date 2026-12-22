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

        # 3. _purge_tombstoned_local_plans deletes only tombstoned plan, protects active uploads, and evicts cache.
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
        PendingOperation.objects.create(entity='project_busy_003', kind='project', state='uploading', payload={})
        RemoteReference.objects.create(project_key='project_shared_001', revision='r1', metadata={})
        RemoteReference.objects.create(project_key='project_keep_002', revision='r2', metadata={})
        RemoteReference.objects.create(project_key='project_busy_003', revision='r3', metadata={})

        purged = views._purge_tombstoned_local_plans([
            {'cloud_key': 'project_shared_001', 'cloud_origin': drive_id},
            {'cloud_key': 'project_busy_003', 'cloud_origin': 'drive_busy_003'},
        ])
        assert purged == [plan.pk]
        assert not PdfPlan.objects.filter(pk=plan.pk).exists()
        assert PdfPlan.objects.filter(pk=keep_plan.pk).exists()
        assert PdfPlan.objects.filter(pk=busy_plan.pk).exists()
        assert not RemoteReference.objects.filter(pk='project_shared_001').exists()
        assert RemoteReference.objects.filter(pk='project_keep_002').exists()
        assert RemoteReference.objects.filter(pk='project_busy_003').exists()
        assert pdf_cache.get_cached_pdf(comp_a, drive_id) is None
        print('[OK] _purge_tombstoned_local_plans removes tombstoned rows safely & protects active uploads')

        # Switch to session B and confirm separate SQLite while sharing PDF cache.
        pdf_cache.put_cached_pdf(comp_a, 'drive_cross_004', sample_pdf, md5=sample_md5, size=len(sample_pdf))
        engine.activate(session_b)
        assert pdf_cache.get_cached_pdf(comp_a, 'drive_cross_004') is not None
        assert not PdfPlan.objects.filter(cloud_key='project_keep_002').exists()
        print('[OK] cross-session cache shared while per-user DB remains isolated')
    finally:
        engine.activate(None)
        connections.close_all()
print('ALL APK PARITY INTEGRITY CHECKS PASSED')
