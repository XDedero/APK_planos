"""Verify concurrency, migration stamp cache, workbook LRU cache, ZIP roundtrip, and button Excel import."""
import io
import json
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))

from openpyxl import Workbook
from pypdf import PdfWriter
from android_runtime import engine


with tempfile.TemporaryDirectory(prefix='planos-perf-smoke-', ignore_cleanup_errors=True) as directory:
    engine.initialize(directory, json.dumps({'apiBase': 'https://test.supabase.co/functions/v1/mobile-api'}))
    identity = {
        'principal_id': 'perf-admin', 'company_id': str(uuid4()), 'username': 'company_owner',
        'rut': '12345678-5', 'first_name': 'Perf', 'last_name': 'Test', 'role': 'administrator',
        'primary_administrator': True, 'company_name': 'Empresa Test', 'base_color': '#126e45',
    }
    session = {'user': identity, 'access_token': 'test-token', 'offline_until': time.time() + 86400}
    engine.activate(session)
    engine.resource('/')

    def call(url, body=None, multipart=None):
        req = {'url': url, 'method': 'POST' if (body is not None or multipart is not None) else 'GET',
               'headers': {'Content-Type': 'application/json'}}
        if body is not None:
            req['body'] = json.dumps(body)
        if multipart is not None:
            req['multipart'] = multipart
        res = json.loads(engine.dispatch(json.dumps(req)))
        assert res['status'] < 400, (url, res)
        return json.loads(res['text']) if 'application/json' in res['headers'].get('Content-Type', '') else res

    # 1. Slow cloud request must NOT block concurrent local UI reads
    def slow_cloud(*args, **kwargs):
        time.sleep(0.35)
        return {'projects': []}

    with patch('android_runtime.cloud.request', side_effect=slow_cloud):
        t = threading.Thread(target=lambda: call('/api/projects/cloud/'))
        t.start()
        time.sleep(0.05)
        t0 = time.perf_counter()
        state = call('/api/native/state/')
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert 'rows' in state
        assert elapsed_ms < 150, f'Local GET blocked during cloud call: {elapsed_ms:.1f} ms'
        t.join()

    # 2. Migration stamp skips warm migrate(), re-runs if stamp missing
    with patch('django.core.management.call_command') as mock_migrate:
        engine.activate(session)
        mock_migrate.assert_not_called()

    stamp_path = engine.active_directory / '.migrated-stamp'
    assert stamp_path.is_file()
    stamp_path.unlink()
    with patch('django.core.management.call_command') as mock_migrate:
        engine.activate(session)
        mock_migrate.assert_called_once()
    assert stamp_path.is_file()
    engine.resource('/')

    # 3. Workbook LRU cache stays accurate on edit + supports formulas and SheetJS <col level="0">
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.urls import reverse
    from mobileApp.models import PdfPlan, PdfMarker, ButtonCategory
    from mobileApp.project_service import export_project, import_project, open_plan_source
    from mobileApp.workbook_service import document_sheets, read_cells, sanitize_col_level

    wb = Workbook()
    ws = wb.active
    ws.title = 'Ficha'
    ws['A1'] = 'Motor'
    ws['B1'] = 10
    ws['C1'] = '=B1*3'
    wb_io = io.BytesIO()
    wb.save(wb_io)
    wb_bytes = wb_io.getvalue()

    sheets_first = document_sheets(wb_bytes)
    sheets_second = document_sheets(wb_bytes)
    assert sheets_first == sheets_second
    sheets_first[0]['rows'] = 999999
    assert document_sheets(wb_bytes)[0]['rows'] != 999999, 'Sheets metadata cache must not share mutable dicts'

    cells1 = read_cells(wb_bytes, 'Ficha', 1, 1, 5, 5)['cells']
    formula_cell = next(c for c in cells1 if c['row'] == 1 and c['col'] == 3)
    assert formula_cell['value'] == '=B1*3'
    assert formula_cell['formula_cached'] is False

    # Mutate cell B1 -> new bytes must bypass old cache
    wb['Ficha']['B1'] = 42
    wb_io2 = io.BytesIO()
    wb.save(wb_io2)
    wb_bytes2 = wb_io2.getvalue()
    cells2 = read_cells(wb_bytes2, 'Ficha', 1, 1, 5, 5)['cells']
    val_b1 = next(c for c in cells2 if c['row'] == 1 and c['col'] == 2)
    assert val_b1['value'] == 42

    # SheetJS <col level="0"> workbook sanitization + import onto a draft button
    with ZipFile(io.BytesIO(wb_bytes2)) as src, ZipFile((tmp := io.BytesIO()), 'w') as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == 'xl/worksheets/sheet1.xml':
                data = data.replace(b'<sheetData>', b'<cols><col min="1" max="1" width="12" level="0"/></cols><sheetData>', 1)
            dst.writestr(item, data)
    col_level_wb = tmp.getvalue()
    assert b'level="0"' not in sanitize_col_level(col_level_wb)

    pdf_io = io.BytesIO()
    pw = PdfWriter()
    pw.add_blank_page(width=600, height=800)
    pw.write(pdf_io)
    pdf_bytes = pdf_io.getvalue()

    user = engine.current_user()
    cat, _ = ButtonCategory.objects.get_or_create(name='Motores')
    plan = PdfPlan.objects.create(name='Plano Picker.pdf', size=len(pdf_bytes), pages=[{'width': 600, 'height': 800}],
                                  imported_by=user, owner_username='company_owner', sectors=[])
    plan.source.save('Plano Picker.pdf', SimpleUploadedFile('Plano Picker.pdf', pdf_bytes))
    draft = call(f'/api/projects/pdf/{plan.pk}/draft/', {})['plan']
    created = call(f"/api/pdf/plans/{draft['id']}/markers/", {'page': 1, 'x': 0.4, 'y': 0.5, 'label': 'B1'})
    marker_id = created['marker']['id']
    assign_url = created['marker']['assign_url']

    import base64
    engine.upload_chunk('c' * 32, base64.b64encode(col_level_wb).decode())
    inspected = call(assign_url, multipart=[
        {'name': 'action', 'value': 'inspect'},
        {'name': 'file', 'file': 'c' * 32, 'filename': 'ficha.xlsx', 'type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'},
    ])
    assert 'Ficha' in inspected['sheets']

    engine.upload_chunk('d' * 32, base64.b64encode(col_level_wb).decode())
    call(assign_url, multipart=[
        {'name': 'action', 'value': 'stage'},
        {'name': 'source_sheet', 'value': 'Ficha'},
        {'name': 'file', 'file': 'd' * 32, 'filename': 'ficha.xlsx', 'type': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'},
    ])
    refreshed_draft = call(f"/api/pdf/plans/{draft['id']}/")
    assert len(refreshed_draft['markers']) == 1
    assert refreshed_draft['markers'][0]['sheet_name'] != ''

    # 4. ZIP_STORED .planproj roundtrip preserves exact PDF & workbook bytes
    saved = call(f"/api/projects/pdf/{draft['id']}/save/", {})
    plan.refresh_from_db()
    archive = export_project('pdf', plan)
    with ZipFile(io.BytesIO(archive)) as zf:
        assert zf.read('plan/source.pdf') == pdf_bytes
    with open_plan_source('pdf', plan) as stream:
        assert stream.read() == pdf_bytes
    kind, reimported = import_project(SimpleUploadedFile('roundtrip.planproj', archive), user)
    assert kind == 'pdf' and reimported.markers.count() == 1

    print(f'PASS: concurrency={elapsed_ms:.1f}ms, stamp cache, workbook LRU cache, ZIP_STORED roundtrip & button Excel import.')
