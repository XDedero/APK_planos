"""End-to-end verification of APK spare parts inventory, rejection stock retention (1389d97), dual supervision, lightbox HTML, and background inbox notifications."""
import contextlib
import datetime
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from PIL import Image
from pypdf import PdfWriter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
os.environ.setdefault('PLANOS_ANDROID_SECRET', 'test-spare-parts-secret-0123456789')
from android_runtime import engine


def make_jpeg_bytes():
    buf = io.BytesIO()
    Image.new('RGB', (24, 24), color=(20, 120, 90)).save(buf, format='JPEG')
    return buf.getvalue()


def make_pdf_bytes():
    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=400, height=500)
    writer.write(buf)
    return buf.getvalue()


def run():
    with tempfile.TemporaryDirectory(prefix='planos-spares-notify-', ignore_cleanup_errors=True) as directory, \
            contextlib.ExitStack() as cleanup:
        engine.initialize(directory, json.dumps({'apiBase': 'https://test.supabase.co/functions/v1/mobile-api'}))
        from django.contrib.auth import get_user_model
        from django.contrib.auth.models import Permission
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.db import connections
        from django.test import RequestFactory
        from mobileApp.models import (
            ButtonCategory,
            Company,
            DefectRepair,
            LatestMaintenance,
            MaintenanceNotification,
            MaintenancePartUsage,
            MaintenanceSubmission,
            PdfMarker,
            PdfPlan,
            SparePart,
            SparePartMovement,
            UserProfile,
        )
        from mobileApp.maintenance_assignments import assignment_data, resolve_supervisors
        from mobileApp.maintenance_reports import review_report
        from mobileApp.maintenance_views import notifications as notifications_view, submit_maintenance
        from mobileApp.repair_views import decline_repair, review_repair, submit_repair
        from mobileApp.spare_part_views import adjust_spare_part_stock, manage_spare_part, spare_part_movements, spare_parts_list
        from android_runtime import cloud, inbox, spare_parts as android_spare_parts, views as android_views

        cleanup.callback(connections.close_all)

        company_id = str(uuid4())
        primary_identity = {
            'principal_id': 'primary:1',
            'company_id': company_id,
            'username': 'company_owner',
            'rut': '11111111-1',
            'first_name': 'Sofía',
            'last_name': 'Principal',
            'role': 'administrator',
            'primary_administrator': True,
            'company_name': 'Empresa Repuestos',
            'base_color': '#0f5c4d',
        }
        engine.activate({'user': primary_identity, 'access_token': 'tok-primary', 'offline_until': time.time() + 86400})
        engine.resource('/')

        User = get_user_model()
        Company.objects.update_or_create(
            pk=company_id,
            defaults={'name': 'Empresa Repuestos', 'slug': 'emp-repuestos', 'status': 'pending_storage', 'drive_ready': True},
        )
        primary_admin = User.objects.get(username='company_owner')
        admin_perm = Permission.objects.get(content_type__app_label='mobileApp', codename='administer_application')

        def make_user(username, *, first_name, last_name, rut, role, primary=False):
            user = User.objects.create_user(username=username, first_name=first_name, last_name=last_name)
            user.is_staff = role == 'administrator'
            user.set_unusable_password()
            user.save()
            if role == 'administrator':
                user.user_permissions.add(admin_perm)
            UserProfile.objects.create(user=user, rut=rut, role=role, is_primary_administrator=primary)
            return user

        sec_admin = make_user('company_member_s1', first_name='Carlos', last_name='Supervisor', rut='22222222-2', role='administrator')
        third_admin = make_user('company_member_s2', first_name='Elena', last_name='Tercera', rut='33333333-3', role='administrator')
        worker = make_user('company_member_w1', first_name='Pedro', last_name='Tecnico', rut='44444444-4', role='worker')

        from django.contrib.messages.storage.fallback import FallbackStorage

        rf = RequestFactory()

        def msg_post(url, user, data=None):
            req = rf.post(url, data=data or {})
            req.user = user
            req.session = {}
            req._messages = FallbackStorage(req)
            return req

        def call_json(view, user, path, payload=None, method=None, **kwargs):
            http_method = method or ('POST' if payload is not None else 'GET')
            if http_method == 'POST':
                req = rf.post(path, data=json.dumps(payload or {}), content_type='application/json')
            else:
                req = rf.get(path, payload or {})
            req.user = user
            resp = view(req, **kwargs)
            return resp.status_code, json.loads(resp.content)

        # ------------------------------------------------------------------
        # 1. Background WorkManager thread simulation for engine.notice_events()
        # ------------------------------------------------------------------
        owner_key = f'{company_id}:{primary_identity["principal_id"]}'
        snap_payload = {
            'revision': 'rev-bg-1',
            'items': [
                {
                    'pk': 901,
                    'kind': 'low_stock',
                    'day': '2026-12-18',
                    'title': 'Stock bajo: Rodamiento SKF',
                    'message': 'El repuesto "Rodamiento SKF" (Obligatorio) tiene 2 unidad(es) disponible(s).',
                    'button_name': 'Rodamiento SKF',
                    'plan_name': 'Inventario de repuestos',
                    'can_dismiss': True,
                },
                {
                    'pk': 902,
                    'kind': 'alert',
                    'day': '2026-12-18',
                    'button_name': 'Bomba 1',
                    'plan_name': 'Planta Sur',
                    'category_name': 'Motores',
                    'responsible_name': 'Pedro Tecnico',
                    'due_date': '2026-12-18',
                    'can_dismiss': False,
                },
            ],
            'reviews': [
                {
                    'pk': 801,
                    'title': 'Cambio de sello',
                    'responsible_name': 'Pedro Tecnico',
                    'button_name': 'Bomba 1',
                    'plan_name': 'Planta Sur',
                    'created_at': '2026-12-18T10:00:00+00:00',
                    'description': 'Se reemplazó rodamiento.',
                    'drive_images': [1],
                    'active_parts': [{'name': 'Rodamiento SKF', 'code': 'SKF-6205', 'quantity': 2, 'stock_deducted': True}],
                }
            ],
            'events': [
                {'id': '801:review', 'kind': 'review'},
                {'id': '901:low_stock:2026-12-18', 'kind': 'low_stock'},
                {'id': '902:alert:2026-12-18', 'kind': 'alert'},
            ],
        }
        worker_out = {}

        class BgClient:
            def __init__(self, session):
                self.session = session

            def request(self, path, data=None, **kwargs):
                if path.startswith('/inbox/changes'):
                    return {'changed': True, 'revision': 'rev-bg-1'}
                if path == '/inbox':
                    return snap_payload
                raise AssertionError(f'Unexpected path {path}')

        def bg_poll():
            try:
                worker_out['res'] = json.loads(engine.notice_events(previous_owner=owner_key, revision='rev-bg-0'))
            except BaseException as exc:
                worker_out['err'] = exc

        with patch('android_runtime.cloud.SessionClient', BgClient):
            t = threading.Thread(target=bg_poll)
            t.start()
            t.join(15)
        assert 'err' not in worker_out, repr(worker_out.get('err'))
        bg_res = worker_out['res']
        assert bg_res['owner'] == owner_key and bg_res['revision'] == 'rev-bg-1'
        ev_by_kind = {e['kind']: e for e in bg_res['events']}
        assert {'review', 'low_stock', 'alert'} <= set(ev_by_kind), bg_res['events']
        assert 'Stock bajo' in ev_by_kind['low_stock']['title'], ev_by_kind['low_stock']
        assert 'Rodamiento SKF' in ev_by_kind['low_stock']['body'], ev_by_kind['low_stock']
        assert 'No se ha registrado' not in ev_by_kind['low_stock']['body'], ev_by_kind['low_stock']

        class UnauthClient:
            def __init__(self, session):
                pass

            def request(self, path, **kwargs):
                raise cloud.CloudError('Sesión expirada', status=401)

        with patch('android_runtime.cloud.SessionClient', UnauthClient):
            unauth = json.loads(engine.notice_events(previous_owner=owner_key, revision='rev-bg-1'))
        assert unauth == {'owner': ''}, unauth

        # ------------------------------------------------------------------
        # 2. Local Django SparePart CRUD, category sort, low_stock & 0f5622a validation
        # ------------------------------------------------------------------
        cat_motores, _ = ButtonCategory.objects.get_or_create(name='Motores', defaults={'maintenance_required': True})
        cat_valvulas, _ = ButtonCategory.objects.get_or_create(name='Válvulas', defaults={'maintenance_required': True})

        # Worker cannot manage/adjust/view movements
        st, _ = call_json(manage_spare_part, worker, '/api/spare-parts/manage/', {'action': 'create', 'name': 'X'})
        assert st == 403

        # Mandatory requires stock + min_stock + alert enabled
        st, err = call_json(
            manage_spare_part,
            primary_admin,
            '/api/spare-parts/manage/',
            {'action': 'create', 'name': 'Sin stock', 'is_mandatory': True},
        )
        assert st == 400 and 'error' in err

        # Mandatory with valid stock=5, min_stock=2
        st, created_mand = call_json(
            manage_spare_part,
            primary_admin,
            '/api/spare-parts/manage/',
            {
                'action': 'create',
                'name': 'Rodamiento SKF 6205',
                'code': 'SKF-6205',
                'description': 'Rodamiento principal motor',
                'is_mandatory': True,
                'stock': 5,
                'min_stock': 2,
                'alert_enabled': True,
                'category_id': str(cat_motores.pk),
            },
        )
        assert st == 200, (st, created_mand)
        mand_id = created_mand['part']['id']
        assert SparePartMovement.objects.filter(
            spare_part_id=mand_id, movement_type=SparePartMovement.MovementType.INITIAL, delta=5,
        ).exists()

        # Non-mandatory without stock + non-mandatory with optional stock & alert_enabled=False
        st, created_opt_nostock = call_json(
            manage_spare_part,
            primary_admin,
            '/api/spare-parts/manage/',
            {'action': 'create', 'name': 'Arandela plana', 'is_mandatory': False, 'category_id': str(cat_valvulas.pk)},
        )
        assert st == 200 and created_opt_nostock['part']['stock'] is None

        st, created_opt_stock = call_json(
            manage_spare_part,
            primary_admin,
            '/api/spare-parts/manage/',
            {
                'action': 'create',
                'name': 'Aceite sintético',
                'is_mandatory': False,
                'stock': 4,
                'min_stock': 2,
                'alert_enabled': False,
                'category_id': str(cat_valvulas.pk),
            },
        )
        assert st == 200 and created_opt_stock['part']['is_low_stock'] is False

        # Category-first ordering: Aceite (Válvulas) vs Rodamiento (Motores)
        st, listed = call_json(spare_parts_list, worker, '/api/spare-parts/', {'category_id': str(cat_motores.pk)}, method='GET')
        assert st == 200
        assert listed['parts'][0]['id'] == mand_id and listed['parts'][0]['category_match'] is True
        assert [p['category_match'] for p in listed['parts']] == [True, False, False]

        # Validation hardening (0f5622a): non-integer id -> 400; excessive stock -> 400
        st, _ = call_json(manage_spare_part, primary_admin, '/api/spare-parts/manage/', {'action': 'update', 'id': 'abc', 'name': 'X'})
        assert st == 400
        st, _ = call_json(
            adjust_spare_part_stock, primary_admin, f'/api/spare-parts/{mand_id}/adjust/',
            {'mode': 'set', 'amount': 9_999_999}, part_id=mand_id,
        )
        assert st == 400

        # Threshold low_stock alert, deduplication, and reset after restock
        with patch('mobileApp.spare_parts.active_administrators', return_value=[primary_admin, sec_admin]):
            st, adj1 = call_json(
                adjust_spare_part_stock, primary_admin, f'/api/spare-parts/{mand_id}/adjust/',
                {'mode': 'set', 'amount': 2, 'note': 'Conteo físico'}, part_id=mand_id,
            )
            assert st == 200 and adj1['part']['is_low_stock'] is True
            assert MaintenanceNotification.objects.filter(kind=MaintenanceNotification.Kind.LOW_STOCK, spare_part_id=mand_id).count() == 2

            # Lowering from 2 -> 1 while already active does NOT duplicate
            st, _ = call_json(
                adjust_spare_part_stock, primary_admin, f'/api/spare-parts/{mand_id}/adjust/',
                {'mode': 'set', 'amount': 1}, part_id=mand_id,
            )
            assert st == 200
            assert MaintenanceNotification.objects.filter(kind=MaintenanceNotification.Kind.LOW_STOCK, spare_part_id=mand_id).count() == 2

            # Restock resets active flag
            st, adj_up = call_json(
                adjust_spare_part_stock, primary_admin, f'/api/spare-parts/{mand_id}/adjust/',
                {'mode': 'restock', 'amount': 4}, part_id=mand_id,
            )
            assert st == 200 and adj_up['part']['stock'] == 5
            assert not SparePart.objects.get(pk=mand_id).low_stock_alert_active

        st, mv = call_json(spare_part_movements, primary_admin, f'/api/spare-parts/{mand_id}/movements/', method='GET', part_id=mand_id)
        assert st == 200 and len(mv['movements']) >= 4

        # ------------------------------------------------------------------
        # 3. Dual supervision (Principal · fijo max 2) & rejection keeps stock (1389d97)
        # ------------------------------------------------------------------
        with patch('mobileApp.maintenance_assignments.eligible_users', return_value=[primary_admin, sec_admin, third_admin, worker]):
            opts = assignment_data(primary_admin)
            assert opts['primary_supervisor'] == primary_admin.username
            assert opts['supervisors'] == [primary_admin.username]

            resolved_pair = resolve_supervisors([sec_admin.username, third_admin.username], users=[primary_admin, sec_admin, third_admin, worker])
            assert [u.username for u in resolved_pair] == [primary_admin.username, sec_admin.username], resolved_pair

        pdf_bytes = make_pdf_bytes()
        plan = PdfPlan.objects.create(
            name='Planta Repuestos.pdf',
            size=len(pdf_bytes),
            pages=[{'width': 400, 'height': 500}],
            imported_by=primary_admin,
            owner_username=primary_admin.username,
            auto_save=True,
        )
        plan.source.save('planta.pdf', SimpleUploadedFile('planta.pdf', pdf_bytes))
        due_day = datetime.date.today()
        marker = PdfMarker.objects.create(
            plan=plan,
            page=1,
            x=0.3,
            y=0.3,
            label='Motor Extractor',
            category=cat_motores,
            maintenance_interval=1,
            maintenance_unit='months',
            last_maintenance=due_day - datetime.timedelta(days=31),
            next_maintenance=due_day,
            maintenance_key=uuid4(),
            maintenance_responsibles=[worker.username],
            maintenance_supervisors=[third_admin.username],
            button_creator=primary_admin.username,
        )
        notice_worker = MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.ALERT,
            maintenance_key=marker.maintenance_key,
            recipient=worker,
            responsible=worker,
            responsible_name=worker.get_full_name(),
            last_maintenance=marker.last_maintenance,
            due_date=due_day,
            plan_name=plan.name,
            button_name=marker.label,
            category_name=cat_motores.name,
            day=due_day,
        )

        class FakeDrive:
            def reserve(self, count):
                return [f'drv-img-{i + 1}' for i in range(count)]

            def upload(self, file_id, photo):
                return None

            def delete(self, file_id):
                return None

        # Submit maintenance with image & used_parts qty=2 -> stock 5 -> 3
        jpg = make_jpeg_bytes()
        req_sub = msg_post(
            f'/notificaciones/{notice_worker.pk}/mantencion/',
            worker,
            data={
                'title': 'Mantención 1',
                'description': 'Cambio parcial',
                'used_parts': json.dumps([{'spare_part_id': mand_id, 'quantity': 2}]),
                'images': [SimpleUploadedFile('foto1.jpg', jpg, content_type='image/jpeg')],
            },
        )
        with patch('mobileApp.maintenance_assignments.eligible_users', return_value=[primary_admin, sec_admin, third_admin, worker]), \
                patch('mobileApp.spare_parts.active_administrators', return_value=[primary_admin, sec_admin, third_admin]), \
                patch('mobileApp.maintenance_reports.EvidenceDrive', FakeDrive):
            resp_sub = submit_maintenance(req_sub, notice_worker.pk)
        assert resp_sub.status_code == 302
        assert SparePart.objects.get(pk=mand_id).stock == 3
        submission = MaintenanceSubmission.objects.get(maintenance_key=marker.maintenance_key, status=MaintenanceSubmission.Status.PENDING)
        # Reviewers must be fixed primary + chosen third_admin (max 2, sec_admin excluded)
        reviewer_ids = set(MaintenanceNotification.objects.filter(review_report=submission).values_list('recipient_id', flat=True))
        assert reviewer_ids == {primary_admin.pk, third_admin.pk}, reviewer_ids

        # REJECT maintenance -> stock MUST STAY 3 (1389d97)!
        with patch('mobileApp.maintenance_assignments.eligible_users', return_value=[primary_admin, sec_admin, third_admin, worker]):
            review_report(submission, third_admin, accept=False)
        assert SparePart.objects.get(pk=mand_id).stock == 3, 'Rejected maintenance must keep deducted stock!'
        assert MaintenancePartUsage.objects.filter(submission=submission, status=MaintenancePartUsage.Status.APPLIED).exists()
        assert not SparePartMovement.objects.filter(spare_part_id=mand_id, movement_type=SparePartMovement.MovementType.REVERSAL).exists()

        # Worker retries with qty=1 -> stock 3 -> 2, and Primary Admin ACCEPTS -> LatestMaintenance.used_parts set
        retry_notice = MaintenanceNotification.objects.get(kind=MaintenanceNotification.Kind.RETRY, recipient=worker, maintenance_key=marker.maintenance_key)
        req_retry = msg_post(
            f'/notificaciones/{retry_notice.pk}/mantencion/',
            worker,
            data={
                'title': 'Mantención aprobada',
                'description': 'Cambio completo',
                'used_parts': json.dumps([{'spare_part_id': mand_id, 'quantity': 1}]),
            },
        )
        with patch('mobileApp.maintenance_assignments.eligible_users', return_value=[primary_admin, sec_admin, third_admin, worker]), \
                patch('mobileApp.spare_parts.active_administrators', return_value=[primary_admin, sec_admin, third_admin]):
            resp_retry = submit_maintenance(req_retry, retry_notice.pk)
        assert resp_retry.status_code == 302
        assert SparePart.objects.get(pk=mand_id).stock == 2
        submission_ok = MaintenanceSubmission.objects.get(maintenance_key=marker.maintenance_key, status=MaintenanceSubmission.Status.PENDING)
        with patch('mobileApp.maintenance_assignments.eligible_users', return_value=[primary_admin, sec_admin, third_admin, worker]):
            review_report(submission_ok, primary_admin, accept=True)
        assert SparePart.objects.get(pk=mand_id).stock == 2
        latest = LatestMaintenance.objects.get(maintenance_key=marker.maintenance_key)
        assert len(latest.used_parts) == 1 and latest.used_parts[0]['name'] == 'Rodamiento SKF 6205' and latest.used_parts[0]['quantity'] == 1

        # Defect repair: dual supervision (max 2), stock kept on reject (1389d97), restored ONLY on decline_repair
        repair_task = DefectRepair.objects.create(
            id=uuid4(),
            maintenance_key=marker.maintenance_key,
            plan_key=plan.cloud_key,
            plan_name=plan.name,
            button_name=marker.label,
            piece='Eje',
            defect='Vibración',
            assigned_by=sec_admin,
            assigner_name=sec_admin.get_full_name(),
            assignee=worker,
            assignee_name=worker.get_full_name(),
        )
        MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.REPAIR,
            repair=repair_task,
            maintenance_key=marker.maintenance_key,
            recipient=worker,
            responsible=worker,
            responsible_name=worker.get_full_name(),
            day=due_day,
            plan_name=plan.name,
            button_name=marker.label,
            message='Arreglo asignado',
        )
        req_rep_sub = msg_post(
            f'/notificaciones/arreglos/{repair_task.pk}/informar/',
            worker,
            data={
                'attempt': '0',
                'title': 'Ajuste eje',
                'description': 'Se cambió buje',
                'used_parts': json.dumps([{'spare_part_id': mand_id, 'quantity': 1}]),
            },
        )
        with patch('mobileApp.maintenance_assignments.eligible_users', return_value=[primary_admin, sec_admin, third_admin, worker]), \
                patch('mobileApp.spare_parts.active_administrators', return_value=[primary_admin, sec_admin, third_admin]):
            resp_rep = submit_repair(req_rep_sub, repair_task.pk)
        assert resp_rep.status_code == 302
        assert SparePart.objects.get(pk=mand_id).stock == 1
        inspect_recipients = set(repair_task.notices.filter(kind=MaintenanceNotification.Kind.INSPECT).values_list('recipient_id', flat=True))
        assert inspect_recipients == {primary_admin.pk, third_admin.pk}, inspect_recipients

        # Primary admin rejects repair -> stock REMAINS 1, all INSPECT notices deleted
        req_rep_rej = msg_post(
            f'/notificaciones/arreglos/{repair_task.pk}/revisar/',
            primary_admin,
            data={'attempt': '1', 'repair_decision': 'reject', 'repair_feedback': 'Falta apretar pernos'},
        )
        with patch('mobileApp.maintenance_assignments.eligible_users', return_value=[primary_admin, sec_admin, third_admin, worker]):
            resp_rej = review_repair(req_rep_rej, repair_task.pk)
        assert resp_rej.status_code == 302
        assert SparePart.objects.get(pk=mand_id).stock == 1
        assert not repair_task.notices.filter(kind=MaintenanceNotification.Kind.INSPECT).exists()

        # Decline flow by an assignee administrator: stock drops 1 -> 0 on submit, restored 0 -> 1 on decline_repair
        admin_repair = DefectRepair.objects.create(
            id=uuid4(),
            maintenance_key=marker.maintenance_key,
            plan_key=plan.cloud_key,
            plan_name=plan.name,
            button_name=marker.label,
            piece='Acople',
            defect='Ruido',
            assigned_by=primary_admin,
            assigner_name=primary_admin.get_full_name(),
            assignee=sec_admin,
            assignee_name=sec_admin.get_full_name(),
        )
        MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.REPAIR,
            repair=admin_repair,
            maintenance_key=marker.maintenance_key,
            recipient=sec_admin,
            responsible=sec_admin,
            responsible_name=sec_admin.get_full_name(),
            day=due_day,
            plan_name=plan.name,
            button_name=marker.label,
            message='Arreglo asignado a admin',
        )
        req_rep_sub2 = msg_post(
            f'/notificaciones/arreglos/{admin_repair.pk}/informar/',
            sec_admin,
            data={
                'attempt': '0',
                'title': 'Intento previo',
                'description': 'Antes de declinar',
                'used_parts': json.dumps([{'spare_part_id': mand_id, 'quantity': 1}]),
            },
        )
        with patch('mobileApp.maintenance_assignments.eligible_users', return_value=[primary_admin, sec_admin, third_admin, worker]), \
                patch('mobileApp.spare_parts.active_administrators', return_value=[primary_admin, sec_admin, third_admin]):
            submit_repair(req_rep_sub2, admin_repair.pk)
        assert SparePart.objects.get(pk=mand_id).stock == 0
        req_decl = msg_post(f'/notificaciones/arreglos/{admin_repair.pk}/declinar/', sec_admin)
        with patch('mobileApp.maintenance_assignments.eligible_users', return_value=[primary_admin, sec_admin, third_admin, worker]):
            resp_decl = decline_repair(req_decl, admin_repair.pk)
        assert resp_decl.status_code == 302
        assert SparePart.objects.get(pk=mand_id).stock == 1
        assert SparePartMovement.objects.filter(spare_part_id=mand_id, movement_type=SparePartMovement.MovementType.REVERSAL).exists()

        # ------------------------------------------------------------------
        # 4. Rendered /notificaciones/ & /administracion/ HTML + spare-part-picker.js sync
        # ------------------------------------------------------------------
        preview_sub = MaintenanceSubmission.objects.create(
            maintenance_key=marker.maintenance_key,
            submitted_by=worker,
            responsible_name=worker.get_full_name(),
            plan_name=plan.name,
            button_name=marker.label,
            title='Foto de revisión lightbox',
            description='Con evidencia adjunta',
            status=MaintenanceSubmission.Status.PENDING,
            last_maintenance=marker.last_maintenance,
            due_date=due_day,
            drive_images=['img-preview-1'],
        )
        MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.REVIEW,
            maintenance_key=marker.maintenance_key,
            review_report=preview_sub,
            recipient=primary_admin,
            responsible=worker,
            responsible_name=worker.get_full_name(),
            due_date=due_day,
            plan_name=plan.name,
            button_name=marker.label,
            day=due_day,
        )
        req_inbox = rf.get('/notificaciones/')
        req_inbox.user = primary_admin
        with patch('mobileApp.maintenance_assignments.eligible_users', return_value=[primary_admin, sec_admin, third_admin, worker]):
            inbox_resp = notifications_view(req_inbox)
        assert inbox_resp.status_code == 200
        html = inbox_resp.content.decode('utf-8')
        assert "lightbox.className = 'evidence-lightbox'" in html and '← Volver' in html and 'Cerrar imagen' in html
        assert 'data-evidence-preview' in html
        assert 'target="_blank"' not in html
        assert '?inventario=1' in html and 'data-open-spare-inventory' in html
        assert 'Rodamiento SKF' in html

        # Worker open inbox renders picker
        MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.ALERT,
            maintenance_key=marker.maintenance_key,
            recipient=worker,
            responsible=worker,
            responsible_name=worker.get_full_name(),
            last_maintenance=marker.last_maintenance,
            due_date=due_day,
            plan_name=plan.name,
            button_name=marker.label,
            category_name=cat_motores.name,
            day=due_day,
        )
        req_w_inbox = rf.get('/notificaciones/')
        req_w_inbox.user = worker
        with patch('mobileApp.maintenance_assignments.eligible_users', return_value=[primary_admin, sec_admin, third_admin, worker]):
            w_html = notifications_view(req_w_inbox).content.decode('utf-8')
        assert 'data-spare-part-picker' in w_html
        assert f'data-category-id="{cat_motores.pk}"' in w_html

        req_mgmt = rf.get('/administracion/')
        req_mgmt.user = primary_admin
        mgmt_resp = android_views.management(req_mgmt)
        assert mgmt_resp.status_code == 200
        assert '?inventario=1' in mgmt_resp.content.decode('utf-8')

        # Quick Node VM verification for spare-part-picker.js immediate input sync (0f5622a)
        node_script = textwrap.dedent("""
            const fs = require('fs');
            const vm = require('vm');
            const assert = require('node:assert/strict');
            const docListeners = new Map();
            function makeEl(tag, attrs = {}) {
                const el = {
                    tagName: tag.toUpperCase(),
                    children: [],
                    parentNode: null,
                    listeners: new Map(),
                    dataset: {},
                    className: '',
                    textContent: '',
                    value: '',
                    hidden: false,
                    disabled: false,
                    isConnected: true,
                    ...attrs,
                    setAttribute(k, v) { el[k] = String(v); },
                    append(...nodes) {
                        for (const n of nodes) {
                            if (!n) continue;
                            if (n.isFragment) el.append(...n.children);
                            else { n.parentNode = el; el.children.push(n); }
                        }
                    },
                    replaceChildren(...nodes) { el.children = []; el.append(...nodes); },
                    addEventListener(type, fn) {
                        if (!el.listeners.has(type)) el.listeners.set(type, []);
                        el.listeners.get(type).push(fn);
                    },
                    matches(sel) {
                        if (sel === '[data-spare-part-picker]') return Boolean(el.hasPickerAttr);
                        if (sel === '[data-picker-search]') return el.roleAttr === 'search';
                        if (sel === '[data-picker-options]') return el.roleAttr === 'options';
                        if (sel === '[data-picker-selected]') return el.roleAttr === 'selected';
                        if (sel === '[data-picker-status]') return el.roleAttr === 'status';
                        if (sel === '[data-picker-input]') return el.roleAttr === 'input';
                        if (sel === '[data-picker-add-id]') return el.dataset.pickerAddId !== undefined;
                        if (sel === 'form') return el.tagName === 'FORM';
                        return false;
                    },
                    closest(sel) {
                        let cur = el;
                        while (cur) { if (cur.matches(sel)) return cur; cur = cur.parentNode; }
                        return null;
                    },
                    querySelector(sel) {
                        for (const c of el.children) {
                            if (c.matches(sel)) return c;
                            const nested = c.querySelector(sel);
                            if (nested) return nested;
                        }
                        return null;
                    },
                    querySelectorAll(sel) {
                        const out = [];
                        for (const c of el.children) {
                            if (c.matches(sel)) out.push(c);
                            out.push(...c.querySelectorAll(sel));
                        }
                        return out;
                    },
                };
                return el;
            }
            const form = makeEl('form');
            const picker = makeEl('div', { hasPickerAttr: true, dataset: { categoryId: 'c1', categoryName: 'Motores' } });
            const search = makeEl('input', { roleAttr: 'search' });
            const options = makeEl('div', { roleAttr: 'options', hidden: true });
            const status = makeEl('p', { roleAttr: 'status', hidden: true });
            const selected = makeEl('div', { roleAttr: 'selected', hidden: true });
            const hiddenInput = makeEl('input', { roleAttr: 'input', value: '[]' });
            picker.append(search, options, status, selected, hiddenInput);
            form.append(picker);
            const part = { id: 7, name: 'Sello mecánico', code: 'SM-7', is_mandatory: true, stock: 10, min_stock: 2, category_match: true, category_name: 'Motores' };
            const doc = {
                querySelectorAll: (sel) => form.querySelectorAll(sel),
                addEventListener(type, fn, capture) {
                    const k = `${type}:${Boolean(capture)}`;
                    if (!docListeners.has(k)) docListeners.set(k, []);
                    docListeners.get(k).push(fn);
                },
                createElement: (tag) => makeEl(tag),
                createDocumentFragment: () => makeEl('fragment', { isFragment: true }),
            };
            const ctx = {
                window: {}, document: doc, location: { origin: 'http://localhost' }, URL,
                fetch: async () => ({ ok: true, json: async () => ({ parts: [part] }) }),
                setTimeout, clearTimeout,
            };
            ctx.window = ctx;
            vm.createContext(ctx);
            vm.runInContext(fs.readFileSync('android/app/src/main/assets/static/mobileApp/spare-part-picker.js', 'utf8'), ctx);
            (async () => {
                for (const fn of docListeners.get('focusin:false') || []) fn({ target: search });
                await new Promise(r => setTimeout(r, 20));
                const addBtn = options.querySelector('[data-picker-add-id]');
                assert.ok(addBtn && addBtn.dataset.pickerAddId === '7');
                for (const fn of docListeners.get('click:false') || []) fn({ target: addBtn });
                const qtyInput = selected.children[0].children.find(c => c.tagName === 'INPUT');
                assert.ok(qtyInput);
                qtyInput.value = '4';
                // Deliberately fire ONLY input (not change) and then submit capture!
                for (const fn of qtyInput.listeners.get('input') || []) fn();
                for (const fn of docListeners.get('submit:true') || []) fn({ target: form });
                assert.equal(hiddenInput.value, JSON.stringify([{ spare_part_id: 7, quantity: 4 }]));
                qtyInput.value = '6';
                for (const fn of docListeners.get('submit:true') || []) fn({ target: form });
                assert.equal(hiddenInput.value, JSON.stringify([{ spare_part_id: 7, quantity: 6 }]));
                console.log('NODE PICKER SYNC OK');
            })();
        """)
        subprocess.run(['node', '-e', node_script], cwd=str(ROOT), check=True)

        # ------------------------------------------------------------------
        # 5. android_runtime/spare_parts.py online cache + offline fallback + offline 503
        # ------------------------------------------------------------------
        cloud_rows = {
            'parts': [
                {'id': 1, 'name': 'Banda', 'code': 'B1', 'description': '', 'is_mandatory': False, 'stock': None, 'min_stock': None, 'alert_enabled': False, 'is_low_stock': False, 'category_id': str(cat_valvulas.pk), 'category_name': 'Válvulas', 'category_match': False},
                {'id': 2, 'name': 'Motor Fan', 'code': 'MF2', 'description': 'Ventilador', 'is_mandatory': True, 'stock': 1, 'min_stock': 2, 'alert_enabled': True, 'is_low_stock': True, 'category_id': str(cat_motores.pk), 'category_name': 'Motores', 'category_match': True},
            ],
            'categories': [{'id': str(cat_motores.pk), 'name': 'Motores'}, {'id': str(cat_valvulas.pk), 'name': 'Válvulas'}],
            'can_manage': True,
            'summary': {'total': 2, 'mandatory': 1, 'low_stock': 1},
        }
        with patch('android_runtime.cloud.request', return_value=cloud_rows):
            st, live_sp = call_json(android_spare_parts.spare_parts_list, primary_admin, '/api/spare-parts/', {'category_id': str(cat_motores.pk)}, method='GET')
        assert st == 200 and len(live_sp['parts']) == 2 and android_spare_parts.cache_path().is_file()

        with patch('android_runtime.cloud.request', side_effect=cloud.CloudError('Sin internet', status=503)):
            st, cached_sp = call_json(
                android_spare_parts.spare_parts_list, primary_admin, '/api/spare-parts/',
                {'category_id': str(cat_motores.pk), 'stock_state': 'low'}, method='GET',
            )
            assert st == 200 and [p['id'] for p in cached_sp['parts']] == [2] and cached_sp['parts'][0]['category_match'] is True

            st_mut, _ = call_json(
                android_spare_parts.manage_spare_part, primary_admin, '/api/spare-parts/manage/',
                {'action': 'create', 'name': 'Offline fail'},
            )
            assert st_mut == 503

        print('PASS: spare_parts_and_notifications_smoke (bg notifications, CRUD/alerts, rejection keeps stock 1389d97, dual supervision, lightbox & picker HTML/JS, offline cache)')


if __name__ == '__main__':
    run()
