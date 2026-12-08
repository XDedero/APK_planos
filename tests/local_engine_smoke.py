"""Exercise the real copied endpoints without any production credentials."""
import io, json, sys, tempfile, base64,time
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
    marker=call(f"/api/pdf/plans/{plan['id']}/markers/",{'page':1,'x':.3,'y':.4,'label':'Pieza de prueba'})
    print('Button response keys:',sorted(marker))
    saved=call(f"/api/projects/pdf/{plan['id']}/save/",{})
    assert saved['saved']['cloud_status']=='pending'
    assert call('/api/native/state/')['count']>=1
    assert call('/api/pdf/plans/'+str(plan['id'])+'/')['id']==plan['id']
    with patch('android_runtime.cloud.request', return_value={'revision':'r1','items':[],'reviews':[],'events':[]}):
        inbox = call('/notificaciones/')
    assert 'Buzón de notificaciones' in inbox['text']
    assert 'native/notifications.js' in inbox['text'] and 'mobileApp/device-push.js' not in inbox['text']
    print('PASS: same HTML, isolated login, PDF import, immediate button, local save, durable outbox.')
