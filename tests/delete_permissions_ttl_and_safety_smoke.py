"""Parity smoke test for upstream 4cb0ffd, 5d07f0e, 3ccf106, and 952851d."""
from datetime import timedelta
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
PYTHON = ROOT / 'python'
if str(PYTHON) not in sys.path:
    sys.path.insert(0, str(PYTHON))

with tempfile.TemporaryDirectory(prefix='planos-parity-4cb0-', ignore_cleanup_errors=True) as tmp:
    os.environ['PLANOS_ANDROID_DATA'] = tmp
    from unittest.mock import patch
    from android_runtime import engine
    engine.initialize(tmp, json.dumps({'apiBase': 'https://test.supabase.co/functions/v1/mobile-api'}))

    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Permission
    from django.core.files.base import ContentFile
    from django.core.management import call_command
    from django.test import Client, RequestFactory
    from django.utils import timezone
    from io import BytesIO
    import openpyxl

    from mobileApp.accounts_views import manage_user
    from mobileApp.authorization import can_delete_plan, capabilities, user_can_delete_plans
    from mobileApp.maintenance_alerts import prune_expired_notifications
    from mobileApp.models import (
        DefectRepair, LivePlanState, MaintenanceNotification, PdfMarker, PdfPlan,
        PlanEditGrant, SavedProject, UserProfile, WorkbookDocument,
    )
    from mobileApp.plan_drafts import copy_document
    from mobileApp.project_views import clear_local_project, permanently_delete_plan_records
    from mobileApp.repair_views import confirm_defect_notification, review_repair
    from mobileApp.views import session_data
    from uuid import uuid4

    User = get_user_model()
    admin_perm = Permission.objects.get(content_type__app_label='mobileApp', codename='administer_application')

    primary = User.objects.create(username='primary_admin', first_name='Ana', last_name='Jefa', is_staff=True)
    primary.set_unusable_password()
    primary.save()
    primary.user_permissions.add(admin_perm)
    UserProfile.objects.create(user=primary, rut='11111111-1', role='administrator', is_primary_administrator=True)

    sec_admin = User.objects.create(username='sec_admin', first_name='Luis', last_name='Admin', is_staff=True)
    sec_admin.set_unusable_password()
    sec_admin.save()
    sec_admin.user_permissions.add(admin_perm)
    UserProfile.objects.create(user=sec_admin, rut='22222222-2', role='administrator', can_delete_plans=False)

    worker = User.objects.create(username='worker_1', first_name='Eva', last_name='Op', is_staff=False)
    worker.set_unusable_password()
    worker.save()
    UserProfile.objects.create(user=worker, rut='33333333-3', role='worker', can_delete_plans=False)

    viewer = User.objects.create(username='viewer_1', first_name='Leo', last_name='Vis', is_staff=False)
    viewer.set_unusable_password()
    viewer.save()
    UserProfile.objects.create(user=viewer, rut='44444444-4', role='viewer', can_delete_plans=False)

    # 1. Deletion permission delegation
    def make_xlsx_bytes():
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = 'Datos'
        ws['A1'] = 'ok'
        buf = BytesIO()
        wb.save(buf)
        return buf.getvalue()

    doc = WorkbookDocument.objects.create(name='book.xlsx', content=make_xlsx_bytes(), updated_by=worker)
    src_doc = WorkbookDocument.objects.create(name='src.xlsx', content=make_xlsx_bytes(), updated_by=worker)
    plan = PdfPlan.objects.create(
        name='Plano Seguridad', source=ContentFile(b'%PDF-1.4\n', name='p.pdf'), size=9,
        pages=[{'width': 600, 'height': 800}], workbook=doc, imported_by=worker,
        owner_username=worker.username, auto_save=True, cloud_key='project_sec_1',
    )
    marker = PdfMarker.objects.create(
        plan=plan, page=1, x=0.5, y=0.5, label='B1', sheet_name='Datos',
        workbook=doc, source_workbook=src_doc, maintenance_key=uuid4(),
    )

    assert user_can_delete_plans(primary) is True
    assert can_delete_plan(primary, plan) is True
    assert user_can_delete_plans(sec_admin) is False
    assert can_delete_plan(sec_admin, plan) is False
    assert user_can_delete_plans(worker) is False
    assert can_delete_plan(worker, plan) is False
    assert capabilities(sec_admin, plan)['can_delete_pdf_plan'] is False
    assert capabilities(worker, plan)['can_delete_pdf_plan'] is False

    # Grant can_delete_plans via accounts_views without forcing relogin
    rf = RequestFactory()
    grant_req = rf.post(
        '/api/administration/users/',
        data=json.dumps({'id': worker.pk, 'action': 'update', 'can_delete_plans': True}),
        content_type='application/json',
    )
    grant_req.user = primary
    resp = manage_user(grant_req)
    assert resp.status_code == 200, resp.content
    payload = json.loads(resp.content)
    assert payload['requires_login'] is False
    assert payload['user']['can_delete_plans'] is True
    worker.refresh_from_db()
    worker.app_profile.refresh_from_db()
    assert user_can_delete_plans(worker) is True
    assert can_delete_plan(worker, plan) is True

    # Viewer with delegated delete permission cannot delete unreachable local-only draft, can delete cloud/saved plan
    viewer.app_profile.can_delete_plans = True
    viewer.app_profile.save(update_fields=['can_delete_plans'])
    viewer.refresh_from_db()
    assert user_can_delete_plans(viewer) is True
    assert can_delete_plan(viewer, plan) is False
    plan.cloud_origin = 'orig_sec_1'
    plan.save(update_fields=['cloud_origin'])
    assert can_delete_plan(viewer, plan) is True

    # android_runtime.engine persists can_delete_plans
    with patch('android_runtime.engine.secret_store'):
        engine.activate({
            'user': {
                'company_id': '00000000-0000-0000-0000-000000000001',
                'principal_id': 'member:99',
                'username': 'delegated_member',
                'first_name': 'Del',
                'last_name': 'User',
                'rut': '55555555-5',
                'role': 'worker',
                'primary_administrator': False,
                'can_delete_plans': True,
                'company_name': 'Empresa Test',
            },
            'access_token': 'a' * 64,
            'refresh_token': 'b' * 64,
        })
        assert engine.current_user().app_profile.can_delete_plans is True
        engine.renew_session({
            'user': {
                'company_id': '00000000-0000-0000-0000-000000000001',
                'principal_id': 'member:99',
                'username': 'delegated_member',
                'first_name': 'Del',
                'last_name': 'User',
                'rut': '55555555-5',
                'role': 'worker',
                'primary_administrator': False,
                'can_delete_plans': False,
                'company_name': 'Empresa Test',
            },
            'access_token': 'a' * 64,
            'refresh_token': 'b' * 64,
        })
        assert engine.current_user().app_profile.can_delete_plans is False

    # 2. Switch back to local test DB state using a fresh migrate/records check on current active DB
    # Re-create users/records inside engine's active db so everything runs cleanly.
    p2 = User.objects.create(username='p2_admin', first_name='Ana', last_name='Jefa', is_staff=True)
    p2.set_unusable_password(); p2.save(); p2.user_permissions.add(admin_perm)
    UserProfile.objects.create(user=p2, rut='11111111-1', role='administrator', is_primary_administrator=True)
    w2 = User.objects.create(username='w2_op', first_name='Eva', last_name='Op', is_staff=False)
    w2.set_unusable_password(); w2.save()
    UserProfile.objects.create(user=w2, rut='33333333-3', role='worker', can_delete_plans=False)

    now = timezone.now()
    old = now - timedelta(hours=25)
    today = timezone.localdate()
    n_update = MaintenanceNotification.objects.create(
        kind='update', recipient=w2, responsible_name='', day=today, plan_name='', button_name='', message='upd', created_at=now,
    )
    n_old_general = MaintenanceNotification.objects.create(
        kind='general', recipient=w2, responsible_name='', day=today, plan_name='', button_name='', title='Old', message='old', created_at=old,
    )
    n_fresh_general = MaintenanceNotification.objects.create(
        kind='general', recipient=w2, responsible_name='', day=today, plan_name='', button_name='', title='New', message='new', created_at=now,
    )
    n_active_defect = MaintenanceNotification.objects.create(
        kind='defect', recipient=p2, responsible_name='', day=today, plan_name='Plano X', button_name='B1',
        maintenance_key=uuid4(), title='Rodamiento', message='Urgencia 9/10 · Rodamiento · B1',
        description='Falla', button_deleted=False, created_at=old,
    )
    assert n_active_defect.can_dismiss is False
    n_active_defect_sib = MaintenanceNotification.objects.create(
        kind='defect', recipient=w2, responsible_name='', day=today, plan_name='Plano X', button_name='B1',
        maintenance_key=n_active_defect.maintenance_key, title='Rodamiento',
        message='Urgencia 9/10 · Rodamiento · B1', description='Falla', button_deleted=False, created_at=old,
    )
    n_alert = MaintenanceNotification.objects.create(
        kind='alert', recipient=w2, responsible=w2, responsible_name='Eva', day=today,
        plan_name='Plano X', button_name='B1', button_deleted=False, created_at=old,
    )
    deleted_count = prune_expired_notifications(now=now)
    assert deleted_count == 2, deleted_count
    assert not MaintenanceNotification.objects.filter(pk__in=[n_update.pk, n_old_general.pk]).exists()
    assert MaintenanceNotification.objects.filter(pk__in=[n_fresh_general.pk, n_active_defect.pk, n_active_defect_sib.pk, n_alert.pk]).count() == 4

    # 3. Defect confirmation removes sibling notices
    confirm_req = rf.post(f'/notificaciones/{n_active_defect.pk}/confirmar-desperfecto/', HTTP_ACCEPT='application/json')
    confirm_req.user = p2
    confirm_resp = confirm_defect_notification(confirm_req, n_active_defect.pk)
    assert confirm_resp.status_code == 204
    assert not MaintenanceNotification.objects.filter(pk__in=[n_active_defect.pk, n_active_defect_sib.pk]).exists()

    # 4. review_repair(fixed=True) deletes repair & matching defect, creates 'Arreglo confirmado'
    mk = uuid4()
    repair = DefectRepair.objects.create(
        id=uuid4(), maintenance_key=mk, plan_key='pk_r', plan_name='Plano R', button_name='M1',
        piece='Sello', defect='Fuga', assigned_by=p2, assignee=w2,
        assigner_name='Ana', assignee_name='Eva', status=DefectRepair.Status.REVIEW, attempt=1,
    )
    n_rep = MaintenanceNotification.objects.create(
        kind='repair', repair=repair, recipient=w2, responsible_name='Eva', day=today,
        plan_name='Plano R', button_name='M1', message='Pendiente',
    )
    n_def_match = MaintenanceNotification.objects.create(
        kind='defect', recipient=p2, responsible_name='', day=today, plan_name='Plano R', button_name='M1',
        maintenance_key=mk, title='Sello', message='Urgencia 8/10 · Sello · M1', description='Fuga',
    )
    rev_req = rf.post(
        f'/notificaciones/arreglos/{repair.pk}/revisar/',
        data={'attempt': '1', 'repair_decision': 'accept'},
    )
    rev_req.user = p2
    from django.contrib.messages.storage.fallback import FallbackStorage
    setattr(rev_req, 'session', {})
    setattr(rev_req, '_messages', FallbackStorage(rev_req))
    rev_resp = review_repair(rev_req, repair.pk)
    assert rev_resp.status_code == 302
    assert not MaintenanceNotification.objects.filter(pk__in=[n_rep.pk, n_def_match.pk]).exists()
    assert MaintenanceNotification.objects.filter(kind='general', recipient=w2, title='Arreglo confirmado').exists()

    # 5. 952851d safety guards: clear_local_project 409 on pending, copy_document lock, permanent delete protects shared source_workbook
    b1 = WorkbookDocument.objects.create(name='b1.xlsx', content=make_xlsx_bytes(), updated_by=p2)
    shared_src = WorkbookDocument.objects.create(name='shared.xlsx', content=make_xlsx_bytes(), updated_by=p2)
    other_plan = PdfPlan.objects.create(
        name='Otro', source=ContentFile(b'%PDF-1.4\n', name='o.pdf'), size=9,
        pages=[{'width': 600, 'height': 800}], workbook=WorkbookDocument.objects.create(name='b2.xlsx', content=make_xlsx_bytes(), updated_by=p2),
        imported_by=p2, owner_username=p2.username, auto_save=True, cloud_key='project_other',
    )
    PdfMarker.objects.create(plan=other_plan, page=1, x=0.2, y=0.2, label='Keep', sheet_name='Datos', workbook=other_plan.workbook, source_workbook=shared_src)

    del_plan = PdfPlan.objects.create(
        name='Borrar', source=ContentFile(b'%PDF-1.4\n', name='d.pdf'), size=9,
        pages=[{'width': 600, 'height': 800}], workbook=b1, imported_by=p2,
        owner_username=p2.username, auto_save=True, cloud_key='project_del',
    )
    PdfMarker.objects.create(plan=del_plan, page=1, x=0.3, y=0.3, label='Gone', sheet_name='Datos', workbook=b1, source_workbook=shared_src, maintenance_key=uuid4())
    PlanEditGrant.objects.create(user=w2, cloud_key='project_del', level='add')
    LivePlanState.objects.create(pdf_plan=del_plan, revision=2, archived_revision=1, editor=p2)

    clear_req = rf.post(f'/api/projects/pdf/{del_plan.pk}/clear-local/')
    clear_req.user = p2
    clear_resp = clear_local_project(clear_req, kind='pdf', plan_id=del_plan.pk)
    assert clear_resp.status_code == 409, clear_resp.content

    from django.db import transaction
    with transaction.atomic():
        cloned = copy_document(b1, {})
        assert cloned is not None and cloned.pk != b1.pk

    permanently_delete_plan_records([del_plan], keep_cloud=True)
    assert not PdfPlan.objects.filter(pk=del_plan.pk).exists()
    assert not PlanEditGrant.objects.filter(cloud_key='project_del').exists()
    assert not LivePlanState.objects.filter(pdf_plan_id=del_plan.pk).exists()
    assert WorkbookDocument.objects.filter(pk=shared_src.pk).exists(), 'Shared source workbook must survive'
    assert not WorkbookDocument.objects.filter(pk=b1.pk).exists(), 'Orphan workbook must be deleted'

    # 6. 3ccf106 & 4cb0ffd template/CSS/JS invariants
    index_html = (PYTHON / 'mobileApp/templates/mobileApp/index.html').read_text(encoding='utf-8')
    assert 'id="pdfPageSelect"' not in index_html
    assert 'id="pdfSaveBadge"' not in index_html
    assert 'plan-primary-actions' not in index_html
    pdf_sec = index_html.split('id="pdfPlanSection"', 1)[1].split('id="pdfProjectSaveStatus"', 1)[0]
    assert 'id="btnRenamePdfPlan"' in pdf_sec and 'id="btnDeletePdfPlan"' in pdf_sec
    assert 'id="fullscreenPage"' in (ROOT / 'android/app/src/main/assets/static/mobileApp/project-workflow.js').read_text(encoding='utf-8')
    proj_css = (ROOT / 'android/app/src/main/assets/static/mobileApp/project-workflow.css').read_text(encoding='utf-8')
    assert '.plan-save-status { color: #15803d; }' in proj_css
    assert '.plan-primary-actions' not in proj_css
    assert '.plan-save-badge' not in proj_css
    pdf_css = (ROOT / 'android/app/src/main/assets/static/mobileApp/pdf-workflow.css').read_text(encoding='utf-8')
    assert '.pdf-view-controls' not in pdf_css
    mgmt_html = (PYTHON / 'mobileApp/templates/mobileApp/management.html').read_text(encoding='utf-8')
    assert 'id="userDeletePlansGroup"' in mgmt_html and 'id="userCanDeletePlans"' in mgmt_html
    notice_html = (PYTHON / 'mobileApp/templates/mobileApp/maintenance_notice_text.html').read_text(encoding='utf-8')
    assert "kind == 'update'" not in notice_html
    inbox_html = (PYTHON / 'mobileApp/templates/mobileApp/maintenance_inbox_content.html').read_text(encoding='utf-8')
    assert 'Confirmar desperfecto' in inbox_html and 'confirm_defect_notification' in inbox_html

    print('PASS: delete permission delegation, permanent delete, 24h TTL, defect confirm, 952851d safety guards, and 3ccf106 UI.')

    # 7. PWA parity checks: can_decline_repair, button_details 403, archive_deleted_button total purge,
    #    permanently_delete_plan_records with extra_* (no local PdfPlan), and inbox template invariants.
    from django.core.exceptions import PermissionDenied
    from mobileApp.button_views import button_details
    from mobileApp.maintenance_reports import archive_deleted_button
    from mobileApp.models import LatestMaintenance, MaintenancePartUsage, MaintenanceSubmission, ResolvedDefect, SparePart
    from mobileApp.repair_views import can_decline_repair, decline_repair

    s2_admin = User.objects.create(username='s2_admin', first_name='Sofía', last_name='Admin2', is_staff=True)
    s2_admin.set_unusable_password(); s2_admin.save(); s2_admin.user_permissions.add(admin_perm)
    UserProfile.objects.create(user=s2_admin, rut='66666666-6', role='administrator', can_delete_plans=False)

    s3_admin = User.objects.create(username='s3_admin', first_name='Diego', last_name='Admin3', is_staff=True)
    s3_admin.set_unusable_password(); s3_admin.save(); s3_admin.user_permissions.add(admin_perm)
    UserProfile.objects.create(user=s3_admin, rut='77777777-7', role='administrator', can_delete_plans=False)

    mk_perm = uuid4()
    rep_by_primary = DefectRepair.objects.create(
        id=uuid4(), maintenance_key=mk_perm, plan_key='pk_p', plan_name='Plano Perm', button_name='B1',
        piece='Eje', defect='Desgaste', assigned_by=p2, assignee=s2_admin,
        assigner_name='Ana', assignee_name='Sofía', status=DefectRepair.Status.OPEN, attempt=0,
    )
    assert can_decline_repair(s2_admin, rep_by_primary) is False
    assert can_decline_repair(w2, rep_by_primary) is False
    req_bad_dec = rf.post(f'/notificaciones/arreglos/{rep_by_primary.pk}/declinar/')
    req_bad_dec.user = s2_admin
    try:
        decline_repair(req_bad_dec, rep_by_primary.pk)
        raise AssertionError('Expected PermissionDenied when ordinary admin declines primary admin repair')
    except PermissionDenied:
        pass

    rep_by_other_admin = DefectRepair.objects.create(
        id=uuid4(), maintenance_key=mk_perm, plan_key='pk_p', plan_name='Plano Perm', button_name='B2',
        piece='Polea', defect='Ruido', assigned_by=s3_admin, assignee=s2_admin,
        assigner_name='Diego', assignee_name='Sofía', status=DefectRepair.Status.OPEN, attempt=0,
    )
    assert can_decline_repair(s2_admin, rep_by_other_admin) is True
    req_ok_dec = rf.post(f'/notificaciones/arreglos/{rep_by_other_admin.pk}/declinar/')
    req_ok_dec.user = s2_admin
    resp_ok_dec = decline_repair(req_ok_dec, rep_by_other_admin.pk)
    assert resp_ok_dec.status_code == 302
    assert MaintenanceNotification.objects.filter(
        kind='general', recipient=s3_admin, title='Solicitud de arreglo eliminada',
        maintenance_key=mk_perm, plan_name='Plano Perm', button_name='B2',
    ).exists()

    rep_for_primary = DefectRepair.objects.create(
        id=uuid4(), maintenance_key=mk_perm, plan_key='pk_p', plan_name='Plano Perm', button_name='B3',
        piece='Tapa', defect='Grieta', assigned_by=s3_admin, assignee=p2,
        assigner_name='Diego', assignee_name='Ana', status=DefectRepair.Status.OPEN, attempt=0,
    )
    assert can_decline_repair(p2, rep_for_primary) is True
    req_p_dec = rf.post(f'/notificaciones/arreglos/{rep_for_primary.pk}/declinar/')
    req_p_dec.user = p2
    assert decline_repair(req_p_dec, rep_for_primary.pk).status_code == 302

    # button_details POST returns 403 JSON when worker attempts to assign a repair
    wb_bd = WorkbookDocument.objects.create(name='bd.xlsx', content=make_xlsx_bytes(), updated_by=p2)
    plan_bd = PdfPlan.objects.create(
        name='Plano BD', source=ContentFile(b'%PDF-1.4\n', name='bd.pdf'), size=9,
        pages=[{'width': 600, 'height': 800}], workbook=wb_bd, imported_by=w2,
        owner_username=w2.username, auto_save=True, cloud_key='project_bd',
    )
    mk_bd = uuid4()
    marker_bd = PdfMarker.objects.create(
        plan=plan_bd, page=1, x=0.4, y=0.4, label='Bomba BD', sheet_name='Datos',
        workbook=wb_bd, maintenance_key=mk_bd,
    )
    req_bd = rf.post(
        f'/api/buttons/pdf/{marker_bd.pk}/details/',
        data=json.dumps({
            'name': 'Bomba BD',
            'maintenance_defects': [{
                'key': 'Sello', 'value': 'Fuga', 'urgency': 5,
                'recipient': str(s2_admin.pk), 'assign_repair': True,
            }],
        }),
        content_type='application/json',
    )
    req_bd.user = w2
    resp_bd = button_details(req_bd, kind='pdf', button_id=marker_bd.pk)
    assert resp_bd.status_code == 403, (resp_bd.status_code, resp_bd.content)

    # archive_deleted_button removes ALL notifications, open submissions, open/review repairs & LatestMaintenance
    sub_bd = MaintenanceSubmission.objects.create(
        maintenance_key=mk_bd, submitted_by=w2, status=MaintenanceSubmission.Status.PENDING,
        last_maintenance=today, due_date=today, plan_name='Plano BD', button_name='Bomba BD',
        responsible_name='Eva', title='Prev', description='Ok', drive_images=[],
    )
    LatestMaintenance.objects.create(maintenance_key=mk_bd, title='Prev', description='Ok', performed_on=today)
    rep_bd = DefectRepair.objects.create(
        id=uuid4(), maintenance_key=mk_bd, plan_key='project_bd', plan_name='Plano BD', button_name='Bomba BD',
        piece='Sello', defect='Fuga', assigned_by=p2, assignee=w2,
        assigner_name='Ana', assignee_name='Eva', status=DefectRepair.Status.REVIEW, attempt=1,
    )
    MaintenanceNotification.objects.create(
        kind='review', review_report=sub_bd, maintenance_key=mk_bd, recipient=p2,
        responsible_name='Eva', day=today, plan_name='Plano BD', button_name='Bomba BD',
    )
    MaintenanceNotification.objects.create(
        kind='defect', maintenance_key=None, recipient=p2,
        responsible_name='', day=today, plan_name='Plano BD', button_name='Bomba BD',
        message='Urgencia 8,0/10 · Sello · Bomba BD', description='Fuga',
    )
    MaintenanceNotification.objects.create(
        kind='repair', repair=rep_bd, maintenance_key=mk_bd, recipient=w2,
        responsible_name='Eva', day=today, plan_name='Plano BD', button_name='Bomba BD',
    )
    archive_deleted_button(marker_bd)
    assert not MaintenanceNotification.objects.filter(plan_name='Plano BD').exists()
    assert not MaintenanceSubmission.objects.filter(pk=sub_bd.pk).exists()
    assert not DefectRepair.objects.filter(pk=rep_bd.pk).exists()
    assert ResolvedDefect.objects.filter(pk=rep_bd.pk).exists()
    assert not LatestMaintenance.objects.filter(pk=mk_bd).exists()

    # permanently_delete_plan_records with plans=[] and extra_* cleans orphan plan artifacts & preserves low_stock/general
    mk_ghost = uuid4()
    rep_ghost = DefectRepair.objects.create(
        id=uuid4(), maintenance_key=mk_ghost, plan_key='project_ghost', plan_name='Plano Borrado', button_name='G1',
        piece='P1', defect='D1', assigned_by=p2, assignee=w2,
        assigner_name='Ana', assignee_name='Eva', status=DefectRepair.Status.DONE, attempt=1,
    )
    sub_ghost = MaintenanceSubmission.objects.create(
        maintenance_key=mk_ghost, submitted_by=w2, status=MaintenanceSubmission.Status.UPLOADING,
        last_maintenance=today, due_date=today, plan_name='Plano Borrado', button_name='G1',
        responsible_name='Eva', title='Up', description='', drive_images=[],
    )
    sp = SparePart.objects.create(name='Rodamiento Test', is_mandatory=True, stock=3, min_stock=1, alert_enabled=True)
    MaintenancePartUsage.objects.create(
        submission=sub_ghost, maintenance_key=mk_ghost, spare_part=sp,
        part_name=sp.name, quantity=2, stock_deducted=True, status=MaintenancePartUsage.Status.RESERVED,
    )
    MaintenanceNotification.objects.create(
        kind='defect', maintenance_key=None, recipient=p2, responsible_name='', day=today,
        plan_name='Plano Borrado', button_name='G1', message='Urgencia 9,0/10 · P1 · G1',
    )
    n_low = MaintenanceNotification.objects.create(
        kind='low_stock', maintenance_key=None, recipient=p2, responsible_name='', day=today,
        plan_name='Plano Borrado', button_name='Rodamiento Test', message='Stock bajo',
    )
    n_gen = MaintenanceNotification.objects.create(
        kind='general', maintenance_key=None, recipient=p2, responsible_name='', day=today,
        plan_name='', button_name='', title='Anuncio', message='General',
    )
    permanently_delete_plan_records(
        [],
        keep_cloud=True,
        extra_cloud_keys=('project_ghost',),
        extra_plan_names=('Plano Borrado',),
    )
    sp.refresh_from_db()
    assert sp.stock == 5, sp.stock
    assert not DefectRepair.objects.filter(pk=rep_ghost.pk).exists()
    assert not MaintenanceSubmission.objects.filter(pk=sub_ghost.pk).exists()
    assert not MaintenanceNotification.objects.filter(plan_name='Plano Borrado', kind='defect').exists()
    assert MaintenanceNotification.objects.filter(pk=n_low.pk).exists()
    assert MaintenanceNotification.objects.filter(pk=n_gen.pk).exists()

    # Template assertions: repair_notice uses item.can_decline_repair; empty hidden when review_page non-empty
    repair_tpl = (PYTHON / 'mobileApp/templates/mobileApp/repair_notice.html').read_text(encoding='utf-8')
    assert 'item.can_decline_repair' in repair_tpl
    inbox_tpl = (PYTHON / 'mobileApp/templates/mobileApp/maintenance_inbox_content.html').read_text(encoding='utf-8')
    assert 'data-review-item' in inbox_tpl
    assert 'data-inbox-empty{% if page or review_page %} hidden{% endif %}' in inbox_tpl

    print('PASS: PWA parity checks (can_decline_repair, button_details 403, total button delete, orphan plan cascade, templates).')
