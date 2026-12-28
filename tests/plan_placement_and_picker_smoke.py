"""Verify legacy auto_save auto-healing and full PDF/DXF button placement & plan mutations across roles."""
import base64
import io
import json
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))

from openpyxl import Workbook
from pypdf import PdfWriter
from android_runtime import engine


def make_pdf():
    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=600, height=800)
    writer.add_blank_page(width=600, height=800)
    writer.write(buf)
    return buf.getvalue()


def make_xlsx(sheets=('FichaMotor',)):
    wb = Workbook()
    ws = wb.active
    ws.title = sheets[0]
    ws['A1'] = 'Equipo'
    ws['B1'] = 'Bomba 1'
    for extra in sheets[1:]:
        ws2 = wb.create_sheet(extra)
        ws2['A1'] = 'Hoja'
        ws2['B1'] = extra
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def api(method, path, body=None, headers=None, multipart=None):
    req = {
        'url': 'https://appassets.androidplatform.net' + path,
        'method': method,
        'headers': dict(headers or {}),
    }
    if multipart is not None:
        req['multipart'] = multipart
    elif body is not None:
        req['body'] = json.dumps(body)
        req['headers'].setdefault('Content-Type', 'application/json')
    raw = json.loads(engine.dispatch(json.dumps(req)))
    parsed = None
    if 'text' in raw:
        try:
            parsed = json.loads(raw['text'])
        except Exception:
            parsed = raw['text']
    return raw['status'], parsed, raw.get('headers', {})


def upload_part(raw_bytes, filename, mime='application/octet-stream'):
    fid = uuid4().hex
    engine.upload_chunk(fid, base64.b64encode(raw_bytes).decode(), True, '')
    return {'name': 'file', 'file': fid, 'filename': filename, 'type': mime}


def live_headers(plan):
    return {
        'X-Live-Plan': f"{plan['kind']}/{plan['cloud_key']}",
        'X-Live-Token': str(uuid4()),
    }


with tempfile.TemporaryDirectory(prefix='planos-placement-smoke-', ignore_cleanup_errors=True) as tmpdir:
    engine.initialize(tmpdir, json.dumps({'apiBase': 'https://test.supabase.co/functions/v1/mobile-api'}))
    from android_runtime import cloud as _cloud
    _cloud.request = lambda *a, **kw: (_ for _ in ()).throw(_cloud.CloudError('Offline smoke', 503))

    company_id = str(uuid4())
    pdf_bytes = make_pdf()
    xlsx_1 = make_xlsx(('FichaMotor',))
    xlsx_2 = make_xlsx(('HojaA', 'HojaB'))
    csv_bytes = 'Equipo,Marca\nBomba 1,ABB\n'.encode('utf-8')

    def switch_user(principal_id, username, rut, role, primary=False):
        session = {
            'user': {
                'principal_id': principal_id,
                'company_id': company_id,
                'username': username,
                'rut': rut,
                'first_name': username,
                'last_name': 'Smoke',
                'role': role,
                'primary_administrator': primary,
                'can_delete_plans': primary,
                'company_name': 'Empresa Smoke',
                'base_color': '#126e45',
            },
            'access_token': 'tok',
            'refresh_token': 'ref',
            'offline_until': time.time() + 86400,
        }
        engine.activate(session)
        (engine.active_directory / 'directory.json').write_text(json.dumps({'users': [], 'categories': []}), encoding='utf-8')
        engine.resource('/')
        return session

    admin_session = switch_user('owner:1', 'company_owner', '12345678-5', 'administrator', primary=True)

    from django.core.files.uploadedfile import SimpleUploadedFile
    from mobileApp.models import ButtonCategory, PdfPlan, Plan, PlanEditGrant, SavedMotor, WorkbookDocument

    cat_free, _ = ButtonCategory.objects.get_or_create(name='Bombas', defaults={'maintenance_required': False})
    cat_maint, _ = ButtonCategory.objects.get_or_create(name='Motores', defaults={'maintenance_required': True})
    piece_wb = WorkbookDocument.objects.create(name='Pieza.xlsx', content=xlsx_1, is_motor=True, updated_by=engine.current_user())
    piece = SavedMotor.objects.create(
        name='Bomba Base', name_key='bomba base', category=cat_free,
        workbook=piece_wb, fingerprint='fp-smoke', data_fingerprint='dfp-smoke',
    )

    # 1. Legacy auto_save=False PDF plan is auto-healed by live_plans.edit (even without GET detail_pdf first)
    legacy_pdf = PdfPlan.objects.create(
        name='LegacyDirect.pdf', size=len(pdf_bytes), pages=[{'width': 600, 'height': 800}],
        imported_by=engine.current_user(), owner_username='company_owner', auto_save=False,
    )
    legacy_pdf.source.save('LegacyDirect.pdf', SimpleUploadedFile('LegacyDirect.pdf', pdf_bytes))
    st, mk, hdrs = api(
        'POST', f'/api/pdf/plans/{legacy_pdf.pk}/markers/',
        {'page': 1, 'x': 0.4, 'y': 0.4, 'origin': 'blank', 'category_id': str(cat_free.pk), 'label': 'Healed 1'},
        headers={'X-Live-Plan': f'pdf/{legacy_pdf.cloud_key}', 'X-Live-Token': str(uuid4())},
    )
    assert st == 201, (st, mk)
    legacy_pdf.refresh_from_db()
    assert legacy_pdf.auto_save is True
    assert hdrs.get('X-Live-Revision'), hdrs

    # 2. Legacy auto_save=False healed by button_details (no X-Live-Plan header) & engine.activate()
    PdfPlan.objects.filter(pk=legacy_pdf.pk).update(auto_save=False)
    st, det, hdrs = api('POST', mk['marker']['details_url'], {'name': 'Healed Details', 'color': '#126e45', 'show_description': False})
    assert st == 200, (st, det)
    legacy_pdf.refresh_from_db()
    assert legacy_pdf.auto_save is True
    assert hdrs.get('X-Live-Revision'), hdrs

    PdfPlan.objects.filter(pk=legacy_pdf.pk).update(auto_save=False)
    engine.activate(admin_session)
    legacy_pdf.refresh_from_db()
    assert legacy_pdf.auto_save is True
    engine.resource('/')

    # 3. Legacy auto_save=False DXF plan auto-healed on create_cad_marker, move, delete
    dxf_svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1000 1000" data-wcs-transform="1 0 0 1 0 0"><rect width="1000" height="1000"/></svg>'
    legacy_dxf = Plan.objects.create(
        name='Legacy.dxf', size=100, svg=dxf_svg,
        imported_by=engine.current_user(), owner_username='company_owner', auto_save=False,
    )
    legacy_dxf.source.save('Legacy.dxf', SimpleUploadedFile('Legacy.dxf', b'0\nEOF\n'))
    st, dxf_mk, _ = api(
        'POST', f'/api/plans/{legacy_dxf.pk}/markers/',
        {'svg_x': 500, 'svg_y': 500, 'origin': 'blank', 'category_id': str(cat_free.pk), 'name': 'DXF Healed'},
        headers={'X-Live-Plan': f'dxf/{legacy_dxf.cloud_key}', 'X-Live-Token': str(uuid4())},
    )
    assert st == 201, (st, dxf_mk)
    legacy_dxf.refresh_from_db()
    assert legacy_dxf.auto_save is True

    # 4. All button placement origins + workbook save + sectors + mutations
    st, plan, _ = api('POST', '/api/pdf/plans/import/', multipart=[upload_part(pdf_bytes, 'Completo.pdf', 'application/pdf')])
    assert st == 201, (st, plan)

    st, staged1, _ = api('POST', '/api/pdf/workbooks/stage-upload/', multipart=[upload_part(xlsx_1, 'uno.xlsx')])
    assert st == 201
    st, m_s1, _ = api('POST', plan['markers_url'], {
        'page': 1, 'x': 0.25, 'y': 0.25, 'origin': 'upload', 'staged_file_id': staged1['staged_file_id'],
        'category_id': str(cat_free.pk), 'label': 'Excel 1',
    }, headers=live_headers(plan))
    assert st == 201, (st, m_s1)

    st, staged2, _ = api('POST', '/api/pdf/workbooks/stage-upload/', multipart=[upload_part(xlsx_2, 'dos.xlsx')])
    assert st == 201
    st, m_s2, _ = api('POST', plan['markers_url'], {
        'page': 1, 'x': 0.35, 'y': 0.25, 'origin': 'upload', 'staged_file_id': staged2['staged_file_id'],
        'category_id': str(cat_free.pk), 'label': 'Excel Multi',
    }, headers=live_headers(plan))
    assert st == 201, (st, m_s2)
    st, sel, _ = api('POST', m_s2['marker']['assign_url'], {
        'action': 'select_source', 'source_workbook_id': m_s2['marker']['workbook']['id'], 'source_sheet': 'HojaB',
    }, headers=live_headers(plan))
    assert st == 200, (st, sel)

    st, m_csv, _ = api('POST', plan['markers_url'], multipart=[
        upload_part(csv_bytes, 'directo.csv', 'text/csv'),
        {'name': 'placement', 'value': json.dumps({
            'page': 1, 'x': 0.45, 'y': 0.25, 'origin': 'upload', 'category_id': str(cat_free.pk), 'label': 'CSV',
        })},
    ], headers=live_headers(plan))
    assert st == 201, (st, m_csv)

    st, m_piece, _ = api('POST', plan['markers_url'], {
        'page': 1, 'x': 0.55, 'y': 0.25, 'origin': 'piece', 'saved_piece_id': piece.pk,
        'category_id': str(cat_free.pk), 'label': 'Pieza',
    }, headers=live_headers(plan))
    assert st == 201, (st, m_piece)

    st, m_copy, _ = api('POST', plan['markers_url'], {
        'page': 1, 'x': 0.65, 'y': 0.25, 'origin': 'copy', 'copy_button_id': m_s1['marker']['id'],
    }, headers=live_headers(plan))
    assert st == 201, (st, m_copy)

    st, mopts, _ = api('GET', '/api/buttons/maintenance-assignment/')
    assert st == 200
    st, m_maint, _ = api('POST', plan['markers_url'], {
        'page': 1, 'x': 0.75, 'y': 0.25, 'origin': 'blank', 'category_id': str(cat_maint.pk),
        'label': 'Motor M1', 'maintenance': {'last_date': '2026-01-15', 'interval': 2, 'unit': 'months'},
        'maintenance_assignment': {'responsibles': mopts['responsibles'], 'supervisors': mopts['supervisors']},
    }, headers=live_headers(plan))
    assert st == 201, (st, m_maint)

    # 5. Worker with 'add' and 'sector' grants
    switch_user('member:2', 'company_member_2', '11111111-1', 'worker', primary=False)
    w_user = engine.current_user()
    w_cat, _ = ButtonCategory.objects.get_or_create(name='Bombas', defaults={'maintenance_required': False})
    sec_id = str(uuid4())
    w_plan = PdfPlan.objects.create(
        name='SectorGrant.pdf', size=len(pdf_bytes), pages=[{'width': 600, 'height': 800}],
        owner_username='company_owner', auto_save=False,
        sectors=[{'id': sec_id, 'name': 'Zona A', 'shape': 'rectangle', 'color': '#22c55e', 'page': 1, 'x': 375, 'y': 500, 'width': 250, 'height': 250, 'rotation': 0}],
    )
    w_plan.source.save('SectorGrant.pdf', SimpleUploadedFile('SectorGrant.pdf', pdf_bytes))
    PlanEditGrant.objects.create(user=w_user, cloud_key=w_plan.cloud_key, level=PlanEditGrant.Level.SECTOR, sector_id=sec_id)
    st, sp, _ = api('GET', f'/api/pdf/plans/{w_plan.pk}/')
    assert st == 200 and sp['auto_save'] is True
    st, s_mk, _ = api('POST', sp['markers_url'], {
        'page': 1, 'x': 0.5, 'y': 0.5, 'origin': 'blank', 'sector_id': sec_id,
        'category_id': str(w_cat.pk), 'label': 'Worker Sector',
    }, headers=live_headers(sp))
    assert st == 201, (st, s_mk)

    from django.db import connections
    connections.close_all()

print('PASS: plan_placement_and_picker_smoke')
