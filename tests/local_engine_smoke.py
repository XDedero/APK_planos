"""Exercise the real copied endpoints without any production credentials."""
import io, json, sys, tempfile, base64, hashlib, time
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'python'))
from android_runtime import engine
with tempfile.TemporaryDirectory(prefix='planos-android-smoke-', ignore_cleanup_errors=True) as directory:
    engine.initialize(directory,json.dumps({'apiBase':'https://test.supabase.co/functions/v1/mobile-api'}))
    def call(url,body=None,multipart=None):
        request={'url':url,'method':'POST' if body is not None or multipart is not None else 'GET','headers':{'Content-Type':'application/json'}}
        if body is not None:request['body']=json.dumps(body)
        if multipart is not None:request['multipart']=multipart
        result=json.loads(engine.dispatch(json.dumps(request)))
        if result['status']>=400:
            raise AssertionError((url,result))
        return json.loads(result['text']) if 'application/json' in result['headers'].get('Content-Type','') else result
    initial=call('/')
    assert 'native/transport.js' in initial['text'] and 'pwa-offline.js' not in initial['text']
    identity={'principal_id':'test-admin','company_id':'5ce63a52-107b-44b6-a986-925d9e02ad24','username':'company_owner',
              'rut':'12345678-5','first_name':'Prueba','last_name':'Local','role':'administrator',
              'primary_administrator':True,'company_name':'Empresa de prueba','base_color':'#a04a00'}
    with patch('android_runtime.engine.secret_store'), patch('android_runtime.cloud.request',return_value={'user':identity,'access_token':'test-personal-session','offline_until':time.time()+86400}):
        session=call('/api/auth/login/',{'username':'12345678-5','password':'not-a-real-password'})
    assert session['user']['company_id']==identity['company_id']
    assert 'access_token' not in str(session)
    from pypdf import PdfWriter
    content=io.BytesIO();pdf=PdfWriter();pdf.add_blank_page(width=600,height=800);pdf.write(content)
    engine.upload_chunk('a'*32,base64.b64encode(content.getvalue()).decode())
    imported=call('/api/pdf/plans/import/',multipart=[{'name':'file','file':'a'*32,'filename':'prueba.pdf','type':'application/pdf'}])
    print('PDF import response keys:',sorted(imported))
    plan=imported.get('plan',imported)
    assert plan['auto_save'] is True
    marker=call(f"/api/pdf/plans/{plan['id']}/markers/",{'page':1,'x':.3,'y':.4,'label':'Pieza de prueba'})
    print('Button response keys:',sorted(marker))
    state0 = call('/api/native/state/')
    assert not state0['drafts'] and state0['count'] == 1
    assert call(plan['detail_url'])['markers'][0]['label'] == 'Pieza de prueba'
    archive = call(plan['export_project_url'])
    engine.upload_chunk('b'*32, base64.b64encode(Path(archive['file']).read_bytes()).decode())
    archive_plan = call('/api/projects/import/', multipart=[
        {'name': 'file', 'file': 'b'*32, 'filename': 'copia.planproj', 'type': 'application/zip'},
    ])['plan']
    assert archive_plan['id'] != plan['id'] and archive_plan['auto_save'] is True
    call(archive_plan['delete_url'], {})
    saved=call(f"/api/projects/pdf/{plan['id']}/save/",{})
    assert saved['saved']['cloud_status']=='pending'

    # Installed versions with bytecode-only migrations stamped just the Django version.
    # Simulate updating an existing account and preserve its saved files and outbox.
    import django
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor
    session_on_device = engine.principal
    MigrationExecutor(connection).migrate([('mobileApp', '0058_plan_edit_grant_sector')])
    legacy_stamp = hashlib.sha256(django.get_version().encode()).hexdigest()
    stamp = engine.active_directory / '.migrated-stamp'
    stamp.write_text(legacy_stamp, encoding='utf-8')
    engine.activate(session_on_device)
    call('/')
    reopened = call(plan['detail_url'])
    assert stamp.read_text(encoding='utf-8') != legacy_stamp
    assert reopened['auto_save'] is True and reopened['markers'][0]['label'] == 'Pieza de prueba'
    engine.upload_chunk('c'*32, base64.b64encode(content.getvalue()).decode())
    after_upgrade = call('/api/pdf/plans/import/', multipart=[
        {'name':'file','file':'c'*32,'filename':'despues.pdf','type':'application/pdf'},
    ])
    assert after_upgrade['auto_save'] is True
    call(after_upgrade['delete_url'], {})

    pending = call('/api/native/state/')
    assert not pending['drafts']
    assert pending['count'] == 1 and pending['rows'][0]['detail_url'] == plan['detail_url']
    assert call('/api/pdf/plans/'+str(plan['id'])+'/')['id']==plan['id']
    from android_runtime.inbox import delivery_events
    def defect_and_update_notice():
        return {'revision': 'r1', 'items': [
            {'pk': 1, 'kind': 'update', 'day': '2026-12-09', 'can_dismiss': True,
             'message': 'Hay una nueva versión de planimetry cl.'},
            {'pk': 2, 'kind': 'defect', 'day': '2026-12-09', 'button_deleted': False,
             'can_dismiss': False, 'can_confirm_defect': True,
             'sender_name': 'Operador', 'plan_name': 'Plano A', 'button_name': 'M1',
             'message': 'Urgencia 9/10 · Rodamiento · M1', 'description': 'Ruido alto'},
        ], 'reviews': [], 'events': [{'id': '1:update', 'kind': 'update'}, {'id': '2:defect', 'kind': 'defect'}]}
    with patch('android_runtime.cloud.request', side_effect=AssertionError('GET /notificaciones/ must not call cloud')):
        initial_inbox = call('/notificaciones/')
    assert 'Buzón de notificaciones' in initial_inbox['text']
    assert 'data-sync-url="/notificaciones/sincronizar/"' in initial_inbox['text']
    assert 'native/notifications.js' in initial_inbox['text'] and 'mobileApp/device-push.js' not in initial_inbox['text']
    with patch('android_runtime.cloud.request', return_value=defect_and_update_notice()):
        synced_inbox = call('/notificaciones/sincronizar/')
    assert synced_inbox['changed'] is True and '?actualizar=1' not in synced_inbox['html']
    assert 'Confirmar desperfecto' in synced_inbox['html'] and 'confirmar-desperfecto' in synced_inbox['html']
    assert 'data-dismiss-form' not in synced_inbox['html']
    with patch('android_runtime.cloud.request', side_effect=AssertionError('Cached /notificaciones/ must not call cloud')):
        inbox = call('/notificaciones/')
    events = list(delivery_events(defect_and_update_notice()))
    assert any(ev['kind'] == 'defect' for ev in events)
    assert '?actualizar=1' not in inbox['text']
    assert 'Buzón de notificaciones' in inbox['text']
    print('PASS: PDF and project drafts, editing, local save, durable outbox, update notice removal and defect confirmation UI.')
