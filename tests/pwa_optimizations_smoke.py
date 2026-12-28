"""Smoke tests for PWA 84bc112 + 53ed86d parity and APK ZIP/cache optimizations."""
from datetime import date, timedelta
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
PYTHON = ROOT / 'python'
if str(PYTHON) not in sys.path:
    sys.path.insert(0, str(PYTHON))

with tempfile.TemporaryDirectory(prefix='planos-pwa-opt-', ignore_cleanup_errors=True) as tmp:
    os.environ['PLANOS_ANDROID_DATA'] = tmp
    from android_runtime import engine, portable

    engine.initialize(tmp, json.dumps({'apiBase': 'https://test.supabase.co/functions/v1/mobile-api'}))

    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Permission
    from django.core.files.base import ContentFile
    from django.test import RequestFactory, override_settings
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from mobileApp import button_descriptions, cloud_save, maintenance_reports, project_views, tenant_runtime, xlsx_package
    from mobileApp.models import (
        ButtonCategory, MaintenanceNotification, PdfMarker, PdfPlan,
        RELONCAVI_COMPANY_ID, SavedProject, UserProfile, WorkbookDocument,
    )
    from mobileApp.plan_workbook import empty_workbook, template_bytes
    from mobileApp.xlsx_package import append_sheet, sheet_names

    User = get_user_model()
    admin_perm = Permission.objects.get(content_type__app_label='mobileApp', codename='administer_application')
    admin = User.objects.create(username='opt_admin', first_name='Opt', last_name='Admin', is_staff=True)
    admin.set_unusable_password()
    admin.save()
    admin.user_permissions.add(admin_perm)
    UserProfile.objects.create(user=admin, rut='11111111-1', role='administrator', is_primary_administrator=True)
    worker = User.objects.create(username='opt_worker', first_name='Opt', last_name='Worker', is_staff=False)
    worker.set_unusable_password()
    worker.save()
    UserProfile.objects.create(user=worker, rut='22222222-2', role='worker', is_primary_administrator=False)
    cat = ButtonCategory.objects.create(name='MotoresOpt', maintenance_required=False)

    # 1. TemplateReader L1 + L2 cache, mixed-case ZIP members, date1904, corrupt ZIP safety
    button_descriptions._TEMPLATE_VALUES_CACHE.clear()
    tpl = template_bytes()
    tpl_sheet = sheet_names(tpl)[0]
    wb1, name1 = append_sheet(empty_workbook(), tpl, tpl_sheet, 'Motor 1')
    doc1 = WorkbookDocument.objects.create(name='Plano.xlsx', content=wb1, plan_mode='template', updated_by=admin)
    with button_descriptions.TemplateReader(doc1) as reader:
        val1 = reader.read(doc1.pk, name1)
    assert val1, 'Expected template values from motor sheet'

    # L1 ref cache hit must not open ZipFile or call _package
    with (
        patch.object(button_descriptions, 'ZipFile', side_effect=AssertionError('L1 ref cache must not open ZipFile')),
        patch.object(button_descriptions.TemplateReader, '_package', side_effect=AssertionError('L1 ref cache must not call _package')),
    ):
        with button_descriptions.TemplateReader(doc1) as reader:
            assert reader.read(doc1.pk, name1) == val1

    # L2 sheet cache hit across appended tab must not call load_document
    wb2, name2 = append_sheet(wb1, tpl, tpl_sheet, 'Motor 2')
    doc2 = WorkbookDocument.objects.create(name='Plano2.xlsx', content=wb2, plan_mode='template', updated_by=admin)
    with patch.object(button_descriptions, 'load_document', side_effect=AssertionError('L2 sheet cache must avoid load_document')):
        with button_descriptions.TemplateReader(doc2) as reader:
            assert reader.read(doc2.pk, name1) == val1
            assert reader.read(doc2.pk, name2) == val1

    assert button_descriptions._workbook_epoch_flag(b'<workbook><workbookPr date1904="0"/></workbook>') == b'\x00'
    assert button_descriptions._workbook_epoch_flag(b'<workbook><workbookPr date1904="1"/></workbook>') == b'\x01'
    assert button_descriptions._workbook_epoch_flag(b'<workbook><workbookPr date1904="true"/></workbook>') == b'\x01'
    assert button_descriptions._workbook_epoch_flag(b'<broken') == b'\x00'

    closed = []

    class TrackingZip(ZipFile):
        def close(self):
            closed.append(True)
            super().close()

    def make_zip(entries):
        buf = BytesIO()
        with ZipFile(buf, 'w') as zf:
            for k, v in entries.items():
                zf.writestr(k, v)
        return buf.getvalue()

    bad_doc = WorkbookDocument.objects.create(name='Corrupt.xlsx', content=make_zip({'xl/workbook.xml': b'<broken'}), updated_by=admin)
    with patch.object(button_descriptions, 'ZipFile', TrackingZip):
        with button_descriptions.TemplateReader(bad_doc) as reader:
            assert reader.read(bad_doc.pk, 'Hoja1') == {}
    assert closed, 'ZipFile must be closed on error'

    mixed_doc = WorkbookDocument.objects.create(
        name='Mixed.xlsx',
        content=make_zip({
            'xl/Workbook.xml': b'<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><workbookPr date1904="0"/><sheets><sheet name="Hoja1" sheetId="1" r:id="rId1"/></sheets></workbook>',
            'xl/_rels/workbook.xml.rels': b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
            'xl/SharedStrings.xml': b'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>Hola</t></si></sst>',
            'xl/Styles.xml': b'<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>',
            'xl/worksheets/sheet1.xml': b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData/></worksheet>',
        }),
        updated_by=admin,
    )
    with button_descriptions.TemplateReader(mixed_doc) as reader:
        _, _, _, _, _, strings_digest, _ = reader._package(mixed_doc.pk)
        assert strings_digest, 'Case-insensitive xl/SharedStrings.xml must be hashed'

    # 2. refresh_button_inboxes(..., created=True) fast path
    from uuid import uuid4
    plan = PdfPlan.objects.create(
        name='OptPlan', source=ContentFile(b'%PDF-1.4\n', name='opt.pdf'), size=9,
        pages=[{'width': 600, 'height': 800}], workbook=doc2, imported_by=admin,
        owner_username=admin.username, auto_save=True, cloud_key='project_opt_1',
    )
    from mobileApp.models import PlanWorkbookSheet
    PlanWorkbookSheet.objects.create(workbook=doc2, name=name1, created_by=admin)
    PlanWorkbookSheet.objects.create(workbook=doc2, name=name2, created_by=admin)
    m_future = PdfMarker.objects.create(
        plan=plan, page=1, x=0.2, y=0.2, label='Futuro', sheet_name=name1, workbook=doc2, category=cat,
        maintenance_key=uuid4(), last_maintenance=date.today(), maintenance_interval=30, maintenance_unit='days',
        next_maintenance=date.today() + timedelta(days=30), maintenance_responsibles=[worker.username],
    )
    with patch.object(maintenance_reports, 'eligible_users', side_effect=AssertionError('Must skip eligible_users for future new button')):
        maintenance_reports.refresh_button_inboxes(m_future, created=True)

    m_due = PdfMarker.objects.create(
        plan=plan, page=1, x=0.4, y=0.4, label='Vencido', sheet_name=name2, workbook=doc2, category=cat,
        maintenance_key=uuid4(), last_maintenance=date.today() - timedelta(days=40), maintenance_interval=10, maintenance_unit='days',
        next_maintenance=date.today() - timedelta(days=30), maintenance_responsibles=[worker.username],
    )
    maintenance_reports.refresh_button_inboxes(m_due, created=True)
    assert MaintenanceNotification.objects.filter(button_name='Vencido').exists()

    # 3. saved_projects?status=1 returns can_delete_plans: None, scopes resume_backups, skips marker COUNT queries
    SavedProject.objects.create(pdf_plan=plan, name=plan.name, saved_by=admin, content=b'')
    rf = RequestFactory()
    st_req = rf.get(f'/api/projects/?status=1&pdf={plan.pk}')
    st_req.user = admin
    with (
        patch('mobileApp.live_plans.resume_backups') as rb_spy,
        CaptureQueriesContext(connection) as q_ctx,
    ):
        st_resp = project_views.saved_projects(st_req)
    assert st_resp.status_code == 200
    rb_spy.assert_called_once_with([plan.pk])
    st_data = json.loads(st_resp.content)
    assert st_data['can_delete_plans'] is None, st_data
    assert not any('COUNT(' in q['sql'].upper() and 'PDFMARKER' in q['sql'].upper() for q in q_ctx), q_ctx.captured_queries

    full_req = rf.get('/api/projects/')
    full_req.user = admin
    full_resp = project_views.saved_projects(full_req)
    full_data = json.loads(full_resp.content)
    assert full_data['can_delete_plans'] is True
    assert full_data['plans'][0]['marker_count'] == 2

    # 4. cloud_save include_sheet_hashes=False, reuse, build_sheets_state, and added_buttons None guard
    base_full = cloud_save.capture_base_state(plan)
    assert isinstance(base_full['sheets'], dict) and len(base_full['sheets']) == 2
    reused = cloud_save.capture_base_state(plan, previous_base=base_full, include_sheet_hashes=False)
    assert reused['sheets'] == base_full['sheets']
    skipped = cloud_save.capture_base_state(plan, previous_base={}, include_sheet_hashes=False)
    assert skipped['sheets'] is None
    assert cloud_save.added_buttons(skipped, base_full) == []
    assert cloud_save.added_buttons(base_full, skipped) == []
    rows = list(doc2.plan_sheets.all())
    built = cloud_save.build_sheets_state(bytes(doc2.content), rows)
    assert set(built.keys()) == {str(r.pk) for r in rows}

    # 5. xlsx_package.packed + portable.attach_manifest work with compresslevel=1
    repacked = xlsx_package.packed({'a.txt': b'hello' * 100})
    with ZipFile(BytesIO(repacked)) as zf:
        assert zf.read('a.txt') == b'hello' * 100
    tmp_wb = Path(tmp) / 'attach.xlsx'
    tmp_pdf = Path(tmp) / 'attach.pdf'
    tmp_wb.write_bytes(wb2)
    tmp_pdf.write_bytes(b'%PDF-1.4\n')
    portable.attach_manifest(tmp_wb, {'name': 'OptPlan'}, tmp_pdf, 'project_opt_1')
    with ZipFile(tmp_wb) as zf:
        assert 'customXml/reloncavi-project.xml' in zf.namelist()

    # 6. tenant_runtime.legacy_workspace_disabled cache + invalidators
    tenant_runtime.invalidate_legacy_workspace_cache()
    with (
        override_settings(PLANOS_CLOUD_MODE=True),
        patch.object(tenant_runtime, '_runtime_cache_enabled', return_value=True),
        patch('mobileApp.models.Company.objects.filter') as cf_mock,
    ):
        cf_mock.return_value.exists.return_value = True
        assert tenant_runtime.legacy_workspace_disabled() is True
        assert tenant_runtime.legacy_workspace_disabled() is True
        assert cf_mock.call_count == 1
        tenant_runtime.invalidate_company_drive_cache(RELONCAVI_COMPANY_ID)
        cf_mock.return_value.exists.return_value = False
        assert tenant_runtime.legacy_workspace_disabled() is False
        assert cf_mock.call_count == 2

    print('PASS: pwa_optimizations_smoke')
