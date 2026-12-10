"""Regression checks and before/after benchmarks for plan duplication and open/list performance."""
import base64
import hashlib
import io
import json
import logging
import shutil
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
from android_runtime import engine, publication, sync  # noqa: E402


@contextmanager
def disposable_device():
    with tempfile.TemporaryDirectory(prefix='planos-dup-perf-') as directory:
        try:
            yield directory
        finally:
            from django.db import connections
            connections.close_all()
            logging.shutdown()


def make_pdf_bytes():
    from pypdf import PdfWriter
    writer = PdfWriter()
    writer.add_blank_page(width=600, height=800)
    stream = io.BytesIO()
    writer.write(stream)
    return stream.getvalue()


def make_workbook_bytes(sheet_count=16):
    from openpyxl import Workbook
    book = Workbook()
    book.active.title = 'Listado'
    for idx in range(1, sheet_count):
        sheet = book.create_sheet(f'Motor {idx}')
        for row in range(1, 25):
            sheet.cell(row=row, column=1, value=f'Equipo {idx}-{row}')
            sheet.cell(row=row, column=2, value=idx * row)
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


with disposable_device() as temporary:
    root = Path(temporary)
    engine.initialize(str(root / 'device'), json.dumps({'apiBase': 'https://test.supabase.co/functions/v1/mobile-api'}))
    identity = {
        'principal_id': 'test-admin',
        'company_id': str(uuid4()),
        'username': 'company_owner',
        'rut': '12345678-5',
        'first_name': 'Prueba',
        'last_name': 'Perf',
        'role': 'administrator',
        'primary_administrator': True,
        'company_name': 'Empresa prueba',
        'base_color': '#1d4ed8',
    }
    engine.activate({'user': identity, 'access_token': 'fake-session', 'offline_until': time.time() + 86400})
    engine.resource('/')

    def call(url, body=None, expected=200):
        req = {
            'url': url,
            'method': 'POST' if body is not None else 'GET',
            'headers': {'Content-Type': 'application/json'},
            'body': json.dumps(body) if body is not None else '',
        }
        res = json.loads(engine.dispatch(json.dumps(req)))
        assert res['status'] == expected, (url, res)
        return json.loads(res['text']) if 'application/json' in res['headers'].get('Content-Type', '') else res

    from django.core.files import File
    from django.core.files.storage import default_storage
    from django.core.files.uploadedfile import SimpleUploadedFile
    from mobileApp.models import PdfPlan, SavedProject, WorkbookDocument
    from mobileApp.plan_workbook import _SHEET_ORDER_CACHE, _cached_sheet_names, workspace_data
    from mobileApp.project_service import export_project, import_downloaded_project, import_project
    from mobileApp.xlsx_package import sheet_names
    from android_runtime.models import PendingOperation, RemoteReference

    pdf_bytes = make_pdf_bytes()
    wb_bytes = make_workbook_bytes(16)

    # ------------------------------------------------------------------
    # 1. Unsaved plans must not appear in /api/native/copies/, avoiding duplicates
    # ------------------------------------------------------------------
    unsaved_pdf = PdfPlan.objects.create(name='Borrador no guardado', size=len(pdf_bytes), imported_by=engine.current_user())
    unsaved_pdf.source.save('unsaved.pdf', SimpleUploadedFile('unsaved.pdf', pdf_bytes))
    saved_pdf = PdfPlan.objects.create(name='Plano guardado', size=len(pdf_bytes), imported_by=engine.current_user())
    saved_pdf.source.save('saved.pdf', SimpleUploadedFile('saved.pdf', pdf_bytes))
    SavedProject.objects.create(pdf_plan=saved_pdf, name=saved_pdf.name, saved_by=engine.current_user(), cloud_status='pending')

    copies_resp = call('/api/native/copies/')['plans']
    assert [row['plan_id'] for row in copies_resp] == [saved_pdf.pk], copies_resp

    # ------------------------------------------------------------------
    # 2. Concurrent open_project + orphan duplicate cleanup
    # ------------------------------------------------------------------
    source_path = root / 'source.pdf'
    source_path.write_bytes(pdf_bytes)
    book_path = root / 'book.xlsx'
    book_path.write_bytes(wb_bytes)

    plan_for_manifest = PdfPlan.objects.create(
        name='Plano compartido', size=len(pdf_bytes), pages=[{'width': 600, 'height': 800}],
        imported_by=engine.current_user(), owner_username='company_owner',
    )
    plan_for_manifest.source.save('ref.pdf', SimpleUploadedFile('ref.pdf', pdf_bytes))
    from mobileApp.plan_workbook import import_workbook
    import_workbook(plan_for_manifest, 'Equipos.xlsx', wb_bytes, engine.current_user(), first_as_listing=True)
    plan_for_manifest.refresh_from_db()
    with ZipFile(io.BytesIO(export_project('pdf', plan_for_manifest))) as zf:
        manifest = json.loads(zf.read('manifest.json'))
    plan_for_manifest.delete()

    canonical_key = 'project_' + uuid4().hex
    item = {
        'id': 'cloud-pdf-1',
        'projectKey': canonical_key,
        'kind': 'pdf',
        'name': 'Plano compartido.pdf',
        'source': 'cloud-file-pdf',
        'workbook': 'cloud-file-xlsx',
        'owner_username': 'company_owner',
        'revision': 'rev-1',
        'can_edit': True,
        'manifest': manifest,
    }

    # Create one unreferenced orphan sharing cloud_origin (must be cleaned up) and one
    # distinct RemoteReference plan sharing cloud_origin (must be preserved).
    orphan = PdfPlan.objects.create(name='Huerfano duplicado', size=len(pdf_bytes), cloud_origin='cloud-pdf-1')
    orphan.source.save('orphan.pdf', SimpleUploadedFile('orphan.pdf', pdf_bytes))
    distinct_key = 'legacy_' + uuid4().hex
    distinct = PdfPlan.objects.create(name='Otro legacy distinto', size=len(pdf_bytes), cloud_origin='cloud-pdf-1', cloud_key=distinct_key)
    distinct.source.save('distinct.pdf', SimpleUploadedFile('distinct.pdf', pdf_bytes))
    RemoteReference.objects.create(pk=distinct_key, revision='legacy-r1', metadata={'id': 'cloud-pdf-1'})

    def delayed_remote(path, data=None, **options):
        if path.split('?', 1)[0] == '/projects/cloud-pdf-1':
            return dict(item)
        if path == '/files/cloud-file-pdf':
            time.sleep(0.12)
            shutil.copyfile(source_path, options['output'])
            return {}
        if path == '/files/cloud-file-xlsx':
            time.sleep(0.12)
            shutil.copyfile(book_path, options['output'])
            return {}
        raise AssertionError(path)

    results = []
    with patch('android_runtime.cloud.request', side_effect=delayed_remote), patch('android_runtime.sync.request', side_effect=delayed_remote):
        def worker():
            results.append(call('/api/projects/cloud/cloud-pdf-1/open/', {}))

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

    assert len(results) == 2
    assert results[0]['plan']['id'] == results[1]['plan']['id']
    assert PdfPlan.objects.filter(cloud_key=canonical_key, draft_of__isnull=True).count() == 1
    assert not PdfPlan.objects.filter(pk=orphan.pk).exists(), 'Orphan duplicate sharing cloud_origin should be cleaned'
    assert PdfPlan.objects.filter(pk=distinct.pk).exists(), 'Distinct RemoteReference entry must be preserved'

    # ------------------------------------------------------------------
    # 3. Publication chain updates draft_of_id, retries (attempts > 0), and invalidates cache
    # ------------------------------------------------------------------
    published_plan = PdfPlan.objects.get(pk=results[0]['plan']['id'])
    draft_plan = PdfPlan.objects.create(
        name=published_plan.name, size=published_plan.size, pages=published_plan.pages,
        draft_of=published_plan, draft_user=engine.current_user(), cloud_origin='cloud-pdf-1',
    )
    saved_row = SavedProject.objects.create(pdf_plan=published_plan, name=published_plan.name, saved_by=engine.current_user(), cloud_status='pending')
    PendingOperation.objects.all().delete()
    cloud_cache_file = engine.active_directory / 'cloud-projects.json'
    cloud_cache_file.write_text(json.dumps({'at': time.time(), 'principal': [identity['company_id'], identity['principal_id']], 'projects': []}), encoding='utf-8')

    base_payload = {
        'kind': 'pdf',
        'plan_id': published_plan.pk,
        'saved_id': saved_row.pk,
        'saved_at': saved_row.saved_at.isoformat(),
        'name': published_plan.name,
        'owner_username': 'company_owner',
        'company_id': identity['company_id'],
        'principal_id': identity['principal_id'],
        'base_revision': 'rev-1',
        'existing': {'source': 'cloud-file-pdf', 'workbook': 'cloud-file-xlsx'},
        'manifest': manifest,
        'pages': published_plan.pages,
        'files': {'source': {}, 'workbook': {}},
    }
    op1 = PendingOperation.objects.create(
        entity=canonical_key,
        kind='project',
        state='pending',
        attempts=0,
        payload=dict(base_payload),
    )
    op2 = PendingOperation.objects.create(
        entity=canonical_key,
        kind='project',
        state='pending',
        attempts=1,  # Previously skipped due to attempts=0 filter!
        payload=dict(base_payload),
    )
    # Process ONLY op1 to verify op2 (attempts=1) gets chained base_revision + draft_of_id gets updated.
    work = publication.context()
    fake_receipt = {
        'id': 'new-src-id', 'source': 'new-src-id', 'workbook': 'new-wb-id',
        'projectKey': canonical_key, 'revision': 'rev-2', 'name': published_plan.name, 'kind': 'pdf',
    }
    class FakeSyncClient:
        def __init__(self, session):
            self.session = session
    call_revs = []
    def chained_publish(operation, *args, **kwargs):
        call_revs.append((operation.pk, operation.payload.get('base_revision')))
        return {**fake_receipt, 'revision': 'rev-2' if operation.pk == op1.pk else 'rev-3'}
    with patch('android_runtime.publication.SessionClient', FakeSyncClient), \
         patch('android_runtime.publication.publish_project', side_effect=chained_publish):
        publication.synchronize(work)

    assert call_revs == [(op1.pk, 'rev-1'), (op2.pk, 'rev-2')], f'Retry op2 should chain rev-2 cleanly: {call_revs}'
    draft_plan.refresh_from_db()
    assert draft_plan.cloud_origin == 'new-src-id'
    assert not cloud_cache_file.exists(), 'cloud-projects.json cache should be invalidated on commit'

    # ------------------------------------------------------------------
    # 4. Controlled before/after performance benchmarks
    # ------------------------------------------------------------------
    # A. Parallel download vs sequential baseline
    def sim_remote(path, data=None, **options):
        if path in ('/files/cloud-file-pdf', '/files/cloud-file-xlsx'):
            time.sleep(0.15)
            shutil.copyfile(source_path if path.endswith('pdf') else book_path, options['output'])
            return {}
        raise AssertionError(path)

    with patch('android_runtime.sync.request', side_effect=sim_remote):
        with tempfile.TemporaryDirectory() as d_seq:
            t0 = time.perf_counter()
            sim_remote('/files/cloud-file-pdf', output=Path(d_seq) / 's.pdf')
            sim_remote('/files/cloud-file-xlsx', output=Path(d_seq) / 'b.xlsx')
            seq_dl_ms = (time.perf_counter() - t0) * 1000
        with tempfile.TemporaryDirectory() as d_par:
            t0 = time.perf_counter()
            sync.download_project_files(item, d_par)
            par_dl_ms = (time.perf_counter() - t0) * 1000

    # B. Legacy ZIP roundtrip (pack + import_project) vs Zero-ZIP (import_downloaded_project)
    with tempfile.TemporaryDirectory() as d_zip:
        zpath = Path(d_zip) / 'project.planproj'
        t0 = time.perf_counter()
        from zipfile import ZIP_DEFLATED
        with ZipFile(zpath, 'w', compression=ZIP_DEFLATED) as z:
            z.writestr('manifest.json', json.dumps(manifest, ensure_ascii=False))
            z.writestr('plan/source.pdf', pdf_bytes)
            z.writestr('workbooks/w1.xlsx', wb_bytes)
        with zpath.open('rb') as stream:
            kind_z, plan_z = import_project(File(stream, name='proyecto.planproj'), engine.current_user(), restore_maintenance=True)
        zip_roundtrip_ms = (time.perf_counter() - t0) * 1000
        plan_z.delete()

    t0 = time.perf_counter()
    kind_nz, plan_nz = import_downloaded_project(manifest, pdf_bytes, wb_bytes, engine.current_user(), restore_maintenance=True)
    zero_zip_ms = (time.perf_counter() - t0) * 1000
    assert kind_nz == 'pdf'

    # C. Sheet order / workbook read before vs after _cached_sheet_names
    doc_id = plan_nz.workbook_id
    doc_a = WorkbookDocument.objects.get(pk=doc_id)
    doc_b = WorkbookDocument.objects.get(pk=doc_id)
    _SHEET_ORDER_CACHE.clear()
    t0 = time.perf_counter()
    raw_names = sheet_names(doc_a.content)
    uncached_sheet_ms = (time.perf_counter() - t0) * 1000
    assert _cached_sheet_names(doc_b) == tuple(raw_names)  # populate cache
    doc_c = WorkbookDocument.objects.get(pk=doc_id)
    t0 = time.perf_counter()
    cached_names = _cached_sheet_names(doc_c)
    cached_sheet_ms = (time.perf_counter() - t0) * 1000
    assert cached_names == tuple(raw_names)

    # D. Cloud list uncached (remote) vs persistent cloud-projects.json cache
    def slow_list(path, *args, **kwargs):
        if path == '/projects':
            time.sleep(0.15)
            return {'projects': [item, {**item, 'id': 'cloud-pdf-dup-id'}]}
        raise AssertionError(path)

    with patch('android_runtime.cloud.request', side_effect=slow_list):
        t0 = time.perf_counter()
        uncached_cloud = call('/api/projects/cloud/')['plans']
        uncached_cloud_ms = (time.perf_counter() - t0) * 1000
        assert len(uncached_cloud) == 1

        t0 = time.perf_counter()
        cached_cloud = call('/api/projects/cloud/')['plans']
        cached_cloud_ms = (time.perf_counter() - t0) * 1000
        assert len(cached_cloud) == 1

    assert par_dl_ms < seq_dl_ms * 0.8, (seq_dl_ms, par_dl_ms)
    assert zero_zip_ms < zip_roundtrip_ms, (zip_roundtrip_ms, zero_zip_ms)
    assert cached_sheet_ms < uncached_sheet_ms, (uncached_sheet_ms, cached_sheet_ms)
    assert cached_cloud_ms < uncached_cloud_ms * 0.4, (uncached_cloud_ms, cached_cloud_ms)

    print(
        f'BENCHMARKS_OK '
        f'download_seq_ms={seq_dl_ms:.2f} download_par_ms={par_dl_ms:.2f} '
        f'zip_import_ms={zip_roundtrip_ms:.2f} zero_zip_import_ms={zero_zip_ms:.2f} '
        f'sheet_uncached_ms={uncached_sheet_ms:.2f} sheet_cached_ms={cached_sheet_ms:.2f} '
        f'cloud_uncached_ms={uncached_cloud_ms:.2f} cloud_cached_ms={cached_cloud_ms:.2f}'
    )
    print('duplication_and_open_perf_smoke OK')
