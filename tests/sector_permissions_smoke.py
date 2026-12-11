"""End-to-end verification of sector-creator permissions, viewer exclusion, and clean names."""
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


with tempfile.TemporaryDirectory(prefix='planos-sector-perms-', ignore_cleanup_errors=True) as directory, contextlib.ExitStack() as cleanup:
    engine.initialize(directory, json.dumps({'apiBase': 'https://test.supabase.co/functions/v1/mobile-api'}))
    from django.contrib.auth import get_user_model
    from django.contrib.auth.models import Permission
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.db import connections
    from django.test import RequestFactory
    from pypdf import PdfWriter
    from mobileApp.authorization import can_manage_all_plan_permissions, can_manage_plan_permissions, manageable_sectors_for_user
    from mobileApp.models import Company, PdfPlan, PlanEditGrant, UserProfile
    from mobileApp.plan_permission_views import edit_plan_draft, plan_edit_permissions
    from mobileApp.project_service import export_project, import_project
    from mobileApp.sector_views import plan_sectors
    from mobileApp.sectors import SectorPermissionDenied, check_sector_permission
    from android_runtime.models import RemoteReference
    cleanup.callback(connections.close_all)

    company_id = str(uuid4())
    owner_identity = {
        'principal_id': 'owner:1', 'company_id': company_id, 'username': 'company_owner',
        'rut': '12345678-5', 'first_name': 'Luis', 'last_name': 'Dueño', 'role': 'administrator',
        'primary_administrator': False, 'company_name': 'Empresa Permisos', 'base_color': '#123456',
    }
    engine.activate({'user': owner_identity, 'access_token': 'tok-owner', 'offline_until': time.time() + 86400})
    engine.resource('/')

    User = get_user_model()
    Company.objects.update_or_create(pk=company_id, defaults={'name': 'Empresa Permisos', 'slug': 'emp-perms', 'status': 'pending_storage', 'drive_ready': True})
    owner_user = User.objects.get(username='company_owner')
    admin_perm = Permission.objects.get(content_type__app_label='mobileApp', codename='administer_application')

    def make_account(username, *, first_name, last_name, rut, role, primary=False):
        user = User.objects.create_user(username=username, first_name=first_name, last_name=last_name)
        user.is_staff = role == 'administrator'
        user.set_unusable_password()
        user.save()
        if role == 'administrator':
            user.user_permissions.add(admin_perm)
        UserProfile.objects.create(user=user, rut=rut, role=role, is_primary_administrator=primary)
        return user

    primary_admin = make_account('company_member_primary', first_name='Sofía', last_name='Principal', rut='11111111-1', role='administrator', primary=True)
    sec_admin = make_account('company_member_secadmin', first_name='Carlos', last_name='Admin', rut='22222222-2', role='administrator')
    worker_creator = make_account('company_member_w1', first_name='Ana', last_name='Creadora', rut='33333333-3', role='worker')
    worker_target = make_account('company_member_w2', first_name='Pedro', last_name='Tecnico', rut='44444444-4', role='worker')
    worker_other = make_account('company_member_w3', first_name='Rosa', last_name='Operaria', rut='55555555-5', role='worker')
    worker_nameless = make_account('company_member_uuid999', first_name='', last_name='', rut='66666666-6', role='worker')
    viewer_user = make_account('company_member_viewer', first_name='Victor', last_name='Visualizador', rut='77777777-7', role='viewer')

    pdf_buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=600, height=800)
    writer.write(pdf_buf)
    pdf_bytes = pdf_buf.getvalue()

    plan = PdfPlan.objects.create(
        name='Plano Principal.pdf', size=len(pdf_bytes), pages=[{'width': 600, 'height': 800}],
        imported_by=owner_user, owner_username=owner_user.username, sectors=[],
    )
    plan.source.save('principal.pdf', SimpleUploadedFile('principal.pdf', pdf_bytes))

    # Give worker_creator 'add' permission on the plan, worker_other 'add' as well.
    PlanEditGrant.objects.create(cloud_key=plan.cloud_key, user=worker_creator, level=PlanEditGrant.Level.ADD)
    PlanEditGrant.objects.create(cloud_key=plan.cloud_key, user=worker_other, level=PlanEditGrant.Level.ADD)

    rf = RequestFactory()

    def call_view(view, user, path, payload=None, **kwargs):
        if payload is None:
            req = rf.get(path)
        else:
            req = rf.post(path, data=json.dumps(payload), content_type='application/json')
        req.user = user
        resp = view(req, **kwargs)
        return resp.status_code, json.loads(resp.content)

    # 1. Sector creation records server-authoritative created_by (cannot be spoofed).
    s1_id = str(uuid4())
    s2_id = str(uuid4())
    s1_payload = {
        'id': s1_id, 'name': 'Sector Norte', 'shape': 'rectangle', 'color': '#22c55e',
        'page': 1, 'x': 250, 'y': 250, 'width': 200, 'height': 200, 'rotation': 0,
        'created_by': 'spoofed_user',
    }
    st, s1_data = call_view(
        plan_sectors, worker_creator, f'/api/projects/pdf/{plan.pk}/sectors/',
        {'action': 'save', 'sector': s1_payload, 'previous': None},
        kind='pdf', plan_id=plan.pk,
    )
    assert st == 200, (st, s1_data)
    assert s1_data['can_manage_plan_permissions'] is True
    assert s1_data['sectors'][0]['created_by'] == worker_creator.username

    # Owner creates Sector S2.
    s2_payload = {
        'id': s2_id, 'name': 'Sector Sur', 'shape': 'rectangle', 'color': '#3b82f6',
        'page': 1, 'x': 600, 'y': 600, 'width': 200, 'height': 200, 'rotation': 0,
    }
    st, _ = call_view(
        plan_sectors, owner_user, f'/api/projects/pdf/{plan.pk}/sectors/',
        {'action': 'save', 'sector': s2_payload, 'previous': None},
        kind='pdf', plan_id=plan.pk,
    )
    assert st == 200
    plan.refresh_from_db()
    s1_saved = next(s for s in plan.sectors if s['id'] == s1_id)
    s2_saved = next(s for s in plan.sectors if s['id'] == s2_id)
    assert s1_saved['created_by'] == worker_creator.username
    assert s2_saved['created_by'] == owner_user.username

    # Owner edits S1 name/color -> created_by stays worker_creator!
    st, _ = call_view(
        plan_sectors, owner_user, f'/api/projects/pdf/{plan.pk}/sectors/',
        {'action': 'save', 'sector': {**s1_saved, 'name': 'Sector Norte Editado'}, 'previous': s1_saved},
        kind='pdf', plan_id=plan.pk,
    )
    assert st == 200
    plan.refresh_from_db()
    s1_saved = next(s for s in plan.sectors if s['id'] == s1_id)
    assert s1_saved['created_by'] == worker_creator.username

    # Older clients don't send server-owned metadata in their previous snapshot.
    sector_url = f'/api/projects/pdf/{plan.pk}/sectors/'
    st, _ = call_view(
        plan_sectors, owner_user, sector_url,
        {'action': 'save', 'sector': {**s2_payload, 'name': 'Sector Sur Editado'}, 'previous': s2_payload},
        kind='pdf', plan_id=plan.pk,
    )
    assert st == 200
    st, _ = call_view(
        plan_sectors, owner_user, sector_url,
        {'action': 'delete', 'id': s2_id, 'previous': s2_payload},
        kind='pdf', plan_id=plan.pk,
    )
    assert st == 409
    st, _ = call_view(
        plan_sectors, owner_user, sector_url,
        {'action': 'save', 'sector': s2_payload,
         'previous': {**s2_payload, 'name': 'Sector Sur Editado'}},
        kind='pdf', plan_id=plan.pk,
    )
    assert st == 200

    # Export / import roundtrip preserves created_by on sectors.
    bundle = export_project('pdf', plan)
    _, reimported = import_project(SimpleUploadedFile('roundtrip.planproj', bundle, content_type='application/zip'), owner_user)
    assert any(s['id'] == s1_id and s.get('created_by') == worker_creator.username for s in reimported.sectors)

    # 2. Primary admin & plan owner have full management; clean names without Supabase IDs; viewer excluded.
    for role_label, actor in (('owner', owner_user), ('primary_admin', primary_admin)):
        st, body = call_view(
            plan_edit_permissions, actor, f'/api/projects/pdf/{plan.pk}/permissions/',
            kind='pdf', plan_id=plan.pk,
        )
        assert st == 200, (role_label, st, body)
        assert body['permission_scope'] == 'full'
        assert set(body['allowed_levels']) == {'add', 'sector', 'full'}
        assert {s['id'] for s in body['sectors']} == {s1_id, s2_id}
        returned_ids = {u['id'] for u in body['users']}
        assert viewer_user.pk not in returned_ids, f'Viewer leaked to {role_label}'
        assert worker_target.pk in returned_ids and worker_nameless.pk in returned_ids
        for u in body['users']:
            assert 'username' not in u
            assert 'company_member_' not in u['name'] and 'company_owner' not in u['name'], u
        nameless_entry = next(u for u in body['users'] if u['id'] == worker_nameless.pk)
        assert nameless_entry['name'] == '66666666-6'

    # 3. Viewers CANNOT view or post permissions, and NO manager can assign permissions to a viewer.
    assert can_manage_plan_permissions(viewer_user, plan) is False
    st_v, _ = call_view(
        plan_edit_permissions, viewer_user, f'/api/projects/pdf/{plan.pk}/permissions/',
        kind='pdf', plan_id=plan.pk,
    )
    assert st_v == 403

    for actor in (owner_user, primary_admin):
        st_bad, body_bad = call_view(
            plan_edit_permissions, actor, f'/api/projects/pdf/{plan.pk}/permissions/',
            {'grants': [{'user_id': viewer_user.pk, 'level': 'sector', 'sector_id': s1_id}]},
            kind='pdf', plan_id=plan.pk,
        )
        assert st_bad == 400 and 'visualizador' in body_bad['error'].lower(), (st_bad, body_bad)

    # Owner assigns existing grants that worker_creator MUST NOT touch:
    # - worker_other keeps 'add'
    # - worker_nameless gets 'sector' on S2 (owner's sector)
    # - sec_admin gets 'full'
    st_seed, body_seed = call_view(
        plan_edit_permissions, owner_user, f'/api/projects/pdf/{plan.pk}/permissions/',
        {'grants': [
            {'user_id': worker_creator.pk, 'level': 'add'},
            {'user_id': worker_other.pk, 'level': 'add'},
            {'user_id': worker_nameless.pk, 'level': 'sector', 'sector_id': s2_id},
            {'user_id': sec_admin.pk, 'level': 'full'},
        ]},
        kind='pdf', plan_id=plan.pk,
    )
    assert st_seed == 200, body_seed

    # 4. Sector creator (worker_creator) can assign/revoke ONLY 'sector' ONLY on S1, never touching other grants!
    assert can_manage_all_plan_permissions(worker_creator, plan) is False
    assert can_manage_plan_permissions(worker_creator, plan) is True
    assert [s['id'] for s in manageable_sectors_for_user(worker_creator, plan)] == [s1_id]

    st_w1, w1_body = call_view(
        plan_edit_permissions, worker_creator, f'/api/projects/pdf/{plan.pk}/permissions/',
        kind='pdf', plan_id=plan.pk,
    )
    assert st_w1 == 200, w1_body
    assert w1_body['permission_scope'] == 'sector_creator'
    assert w1_body['allowed_levels'] == ['sector']
    assert [s['id'] for s in w1_body['sectors']] == [s1_id]
    w1_user_ids = {u['id'] for u in w1_body['users']}
    assert worker_target.pk in w1_user_ids
    assert viewer_user.pk not in w1_user_ids
    assert sec_admin.pk not in w1_user_ids
    assert worker_other.pk not in w1_user_ids
    assert worker_nameless.pk not in w1_user_ids

    # worker_creator CANNOT assign 'add', 'full', S2, viewer, or overwrite worker_other!
    for bad_grant in [
        {'user_id': worker_target.pk, 'level': 'add'},
        {'user_id': worker_target.pk, 'level': 'full'},
        {'user_id': worker_target.pk, 'level': 'sector', 'sector_id': s2_id},
        {'user_id': viewer_user.pk, 'level': 'sector', 'sector_id': s1_id},
        {'user_id': worker_other.pk, 'level': 'sector', 'sector_id': s1_id},
        {'user_id': sec_admin.pk, 'level': 'sector', 'sector_id': s1_id},
    ]:
        st_forbid, body_forbid = call_view(
            plan_edit_permissions, worker_creator, f'/api/projects/pdf/{plan.pk}/permissions/',
            {'grants': [bad_grant]},
            kind='pdf', plan_id=plan.pk,
        )
        assert st_forbid == 400, (bad_grant, st_forbid, body_forbid)

    # worker_creator grants worker_target 'sector' on S1 -> succeeds and preserves all other grants!
    st_w1_ok, body_w1_ok = call_view(
        plan_edit_permissions, worker_creator, f'/api/projects/pdf/{plan.pk}/permissions/',
        {'grants': [{'user_id': worker_target.pk, 'level': 'sector', 'sector_id': s1_id}]},
        kind='pdf', plan_id=plan.pk,
    )
    assert st_w1_ok == 200, body_w1_ok
    assert PlanEditGrant.objects.get(cloud_key=plan.cloud_key, user=worker_target).sector_id == s1_id
    assert PlanEditGrant.objects.get(cloud_key=plan.cloud_key, user=worker_other).level == 'add'
    assert PlanEditGrant.objects.get(cloud_key=plan.cloud_key, user=worker_nameless).sector_id == s2_id
    assert PlanEditGrant.objects.get(cloud_key=plan.cloud_key, user=sec_admin).level == 'full'

    # worker_target's sector permission is enforced on S1 only.
    st_draft, draft_body = call_view(
        edit_plan_draft, worker_target, f'/api/projects/pdf/{plan.pk}/draft/', {},
        kind='pdf', plan_id=plan.pk,
    )
    assert st_draft == 200, draft_body
    draft_obj = PdfPlan.objects.get(pk=draft_body['plan']['id'])
    check_sector_permission(worker_target, draft_obj, s1_id)
    try:
        check_sector_permission(worker_target, draft_obj, s2_id)
        raise AssertionError('Expected SectorPermissionDenied for S2')
    except SectorPermissionDenied:
        pass

    # Secondary admin who creates Sector S3 ONLY manages S3 with level='sector' (NOT owner/primary admin full powers).
    s3_id = str(uuid4())
    st_s3, _ = call_view(
        plan_sectors, sec_admin, f'/api/projects/pdf/{plan.pk}/sectors/',
        {'action': 'save',
         'sector': {'id': s3_id, 'name': 'Sector Admin2', 'shape': 'circle', 'color': '#ef4444', 'page': 1, 'x': 400, 'y': 400, 'width': 120, 'height': 120, 'rotation': 0},
         'previous': None},
        kind='pdf', plan_id=plan.pk,
    )
    assert st_s3 == 200
    plan.refresh_from_db()
    st_sec, body_sec = call_view(
        plan_edit_permissions, sec_admin, f'/api/projects/pdf/{plan.pk}/permissions/',
        kind='pdf', plan_id=plan.pk,
    )
    assert st_sec == 200
    assert body_sec['permission_scope'] == 'sector_creator'
    assert body_sec['allowed_levels'] == ['sector']
    assert [s['id'] for s in body_sec['sectors']] == [s3_id]

    # 5. Android runtime views.edit_grants validates sector_creator scope locally via engine.dispatch before cloud call.
    w1_android_identity = {
        'principal_id': 'member:w1', 'company_id': company_id, 'username': worker_creator.username,
        'rut': '33333333-3', 'first_name': 'Ana', 'last_name': 'Creadora', 'role': 'worker',
        'primary_administrator': False, 'company_name': 'Empresa Permisos', 'base_color': '#123456',
    }
    engine.activate({'user': w1_android_identity, 'access_token': 'tok-w1', 'offline_until': time.time() + 86400})
    engine.resource('/')
    active_w1 = engine.current_user()
    Company.objects.update_or_create(pk=company_id, defaults={'name': 'Empresa Permisos', 'slug': 'emp-perms', 'status': 'pending_storage', 'drive_ready': True})
    android_owner = User.objects.create_user(username='company_owner', first_name='Luis', last_name='Dueño')
    android_plan = PdfPlan.objects.create(
        name='Plano Android.pdf', size=len(pdf_bytes), pages=[{'width': 600, 'height': 800}],
        imported_by=android_owner, owner_username=android_owner.username,
        sectors=[
            {**s1_saved, 'created_by': active_w1.username},
            {**s2_saved, 'created_by': android_owner.username},
        ],
    )
    android_plan.source.save('android.pdf', SimpleUploadedFile('android.pdf', pdf_bytes))
    PlanEditGrant.objects.create(cloud_key=android_plan.cloud_key, user=active_w1, level=PlanEditGrant.Level.ADD)
    RemoteReference.objects.update_or_create(pk=android_plan.cloud_key, defaults={'revision': 'rev-a', 'metadata': {}})

    cloud_calls = []
    def mock_cloud(path, data=None, method='GET', **kw):
        cloud_calls.append((method, path, data))
        if method == 'GET':
            return {
                'supports_levels': True, 'supports_sectors': True,
                'permission_scope': 'sector_creator', 'allowed_levels': ['sector'],
                'sectors': [{'id': s1_id, 'name': 'Sector Norte Editado', 'page': 1, 'created_by': active_w1.username}],
                'users': [{'id': 99, 'name': 'Pedro Tecnico', 'can_edit': False, 'level': '', 'sector_id': ''}],
            }
        return {
            'supports_levels': True, 'supports_sectors': True,
            'permission_scope': 'sector_creator', 'allowed_levels': ['sector'],
            'sectors': [{'id': s1_id, 'name': 'Sector Norte Editado', 'page': 1, 'created_by': active_w1.username}],
            'users': [{'id': 99, 'name': 'Pedro Tecnico', 'can_edit': True, 'level': 'sector', 'sector_id': s1_id}],
        }

    def android_call(url, body=None):
        res = json.loads(engine.dispatch(json.dumps({
            'url': url,
            'method': 'POST' if body is not None else 'GET',
            'headers': {'Content-Type': 'application/json'},
            'body': json.dumps(body) if body is not None else '',
        })))
        return res['status'], json.loads(res['text'])

    with patch('android_runtime.cloud.request', side_effect=mock_cloud):
        # Blocked level ('add') fails locally BEFORE posting to cloud.
        st_b1, _ = android_call(f'/api/projects/pdf/{android_plan.pk}/permissions/', {'grants': [{'user_id': 99, 'level': 'add'}]})
        assert st_b1 == 400
        assert all(m == 'GET' for m, _, _ in cloud_calls)

        # Blocked sector (S2 created by owner) fails locally BEFORE posting to cloud.
        st_b2, _ = android_call(f'/api/projects/pdf/{android_plan.pk}/permissions/', {'grants': [{'user_id': 99, 'level': 'sector', 'sector_id': s2_id}]})
        assert st_b2 == 400
        assert all(m == 'GET' for m, _, _ in cloud_calls)

        # Valid 'sector' on S1 forwards to cloud cleanly.
        st_ok, _ = android_call(f'/api/projects/pdf/{android_plan.pk}/permissions/', {'grants': [{'user_id': 99, 'level': 'sector', 'sector_id': s1_id}]})
        assert st_ok == 200
        assert any(m == 'POST' for m, _, _ in cloud_calls)

    print('PASS: sector creator permissions, viewer exclusion, non-clobbering grants, clean user names, and Android runtime checks.')
