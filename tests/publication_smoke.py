"""Full device save/retry/update/delete with fictitious cloud storage."""
import base64,copy,hashlib,io,json,logging,subprocess,sys,tempfile,threading,time
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'python'))
from android_runtime import engine,publication
from android_runtime.cloud import CloudError

with tempfile.TemporaryDirectory(prefix='planos-publication-') as temporary:
    try:
        engine.initialize(temporary,json.dumps({'apiBase':'https://test.supabase.co/functions/v1/mobile-api'}))
        identity={'principal_id':'test-admin','company_id':str(uuid4()),'username':'company_owner','rut':'12345678-5',
                  'first_name':'Prueba','last_name':'Local','role':'administrator','primary_administrator':True,
                  'company_name':'Empresa ficticia','base_color':'#a04a00'}
        session={'user':identity,'access_token':'fake-personal-session','offline_until':time.time()+86400}
        engine.activate(session);engine.resource('/')
        def call(url,data=None):
            result=json.loads(engine.dispatch(json.dumps({'url':url,'method':'POST' if data is not None else 'GET',
                'headers':{'Content-Type':'application/json'},'body':json.dumps(data) if data is not None else ''})))
            assert result['status']<300,(url,result)
            return json.loads(result['text'])
        from pypdf import PdfWriter
        from mobileApp.models import PdfPlan,SavedProject
        from android_runtime.models import PendingOperation,RemoteReference
        stream=io.BytesIO();pdf=PdfWriter();pdf.add_blank_page(width=600,height=800);pdf.write(stream)
        engine.upload_chunk('a'*32,base64.b64encode(stream.getvalue()).decode())
        imported=json.loads(engine.dispatch(json.dumps({'url':'/api/pdf/plans/import/','method':'POST','multipart':[
            {'name':'file','file':'a'*32,'filename':'Prueba de subida.pdf','type':'application/pdf'}]})))
        assert imported['status']==201,imported
        response=json.loads(imported['text']);plan=response.get('plan',response)
        call(plan['markers_url'],{'page':1,'x':.2,'y':.3,'label':'Motor de prueba'})
        sectors=[{'id':str(uuid4()),'name':'Sector de prueba','shape':'rectangle','color':'#dd6600','page':1,
                  'x':250,'y':250,'width':100,'height':100,'rotation':0}]
        PdfPlan.objects.filter(pk=plan['id']).update(sectors=sectors)
        call(plan['save_project_url'],{})
        operation=PendingOperation.objects.get(kind='project')
        work=publication.context();transfers={};begins={};receipts={};published_sources={};fail_once=[True];calls=[]
        class FakeClient:
            def __init__(self,session):self.session=copy.deepcopy(session)
            def request(self,path,data=None,**kwargs):
                calls.append((self.session['user']['company_id'],path))
                if path=='/publications/begin':
                    key=data['operation_id'];assert data['protocol']==2 and set(data['files'])=={'source','workbook'}
                    if key in begins:assert begins[key]==data,'A retry changed the immutable upload bytes'
                    begins[key]=data
                    if key in receipts:return {'committed':True,'receipt':receipts[key]}
                    if data.get('metadata_only'):
                        receipt={'id':'test-cloud-source','source':'test-cloud-source','workbook':'test-cloud-workbook',
                                 'projectKey':data['project_key'],'revision':hashlib.sha256(key.encode()).hexdigest(),
                                 'name':data['name'],'kind':'pdf',
                                 'files':{'source':{'size':str(data['files']['source']['size']),'md5Checksum':data['files']['source']['md5'],'sha256Checksum':data['files']['source']['sha256']},
                                          'workbook':{'size':str(data['files']['workbook']['size']),'md5Checksum':data['files']['workbook']['md5'],'sha256Checksum':data['files']['workbook']['sha256']}}}
                        receipts[key]=receipt
                        return {'committed':True,'receipt':receipt}
                    return {'operation_id':key}
                if '/upload/' in path:
                    key=path.split('/')[2];role=path.rsplit('/',1)[-1]
                    project_key=begins[key]['project_key']
                    if role=='source' and project_key in published_sources:
                        assert kwargs.get('method')!='PUT','Updating a project must not send PDF bytes'
                        return {'offset':len(published_sources[project_key])}
                    parts=transfers.setdefault((key,role),bytearray())
                    if kwargs.get('method')=='PUT':
                        start=int(kwargs['extra_headers']['Content-Range'].split()[1].split('-')[0]);assert start==len(parts)
                        parts.extend(kwargs['binary'])
                        if role=='workbook' and fail_once[0]:fail_once[0]=False;raise CloudError('Interrupción de prueba',503)
                    return {'offset':len(parts)}
                if path=='/publications/commit':
                    key=data['operation_id'];payload=begins[key]
                    source=published_sources.get(payload['project_key'])
                    if source is None:
                        source=bytes(transfers[(key,'source')])
                    assert hashlib.md5(source).hexdigest()==payload['files']['source']['md5']
                    assert hashlib.md5(transfers[(key,'workbook')]).hexdigest()==payload['files']['workbook']['md5']
                    published_sources[payload['project_key']]=source
                    receipt={'id':'test-cloud-source','source':'test-cloud-source','workbook':'test-cloud-workbook',
                             'projectKey':payload['project_key'],'revision':hashlib.sha256(key.encode()).hexdigest(),
                             'name':payload['name'],'kind':'pdf',
                             'files':{'source':{'size':str(payload['files']['source']['size']),'md5Checksum':payload['files']['source']['md5'],'sha256Checksum':payload['files']['source']['sha256']},
                                      'workbook':{'size':str(payload['files']['workbook']['size']),'md5Checksum':payload['files']['workbook']['md5'],'sha256Checksum':payload['files']['workbook']['sha256']}}}
                    receipts[key]=receipt;return receipt
                raise AssertionError(path)
        with patch('android_runtime.publication.SessionClient',FakeClient):
            first=publication.synchronize(work)
            assert first['retry'] and SavedProject.objects.get().cloud_status=='error'
            second=publication.synchronize(work)
            assert not second['retry'] and second['count']==0
            assert SavedProject.objects.get().cloud_status=='synced'
            assert PdfPlan.objects.get(pk=plan['id']).cloud_origin=='test-cloud-source'
            assert PendingOperation.objects.get().state=='done'
            root=Path(temporary);(root/'uploaded.xlsx').write_bytes(transfers[(str(operation.pk),'workbook')]);(root/'source.pdf').write_bytes(stream.getvalue())
            subprocess.run(['node',str(ROOT/'tests/verify_pwa_fixture.js'),str(ROOT.parent/'proyectomobile/scripts/cloud-workbook.js'),
                            str(root/'uploaded.xlsx'),str(root/'source.pdf'),operation.entity],check=True)
            # Two queued saves use the preceding confirmed revision rather than
            # conflicting with the application's own earlier save.
            prior=RemoteReference.objects.get(pk=operation.entity).revision
            call(plan['markers_url'],{'page':1,'x':.5,'y':.5,'label':'Segundo motor'})
            call(plan['save_project_url'],{})
            PendingOperation.objects.filter(entity=operation.entity,state='pending').update(attempts=1)
            call(plan['save_project_url'],{})
            assert publication.synchronize(work)['count']==0
            queued=list(PendingOperation.objects.order_by('created_at'))
            assert begins[str(queued[1].pk)]['base_revision']==prior
            assert begins[str(queued[2].pk)]['base_revision']==receipts[str(queued[1].pk)]['revision']
            assert all(company==identity['company_id'] for company,_ in calls)
            # A background job must finish in its own database even if another
            # company logs in while the transfer is outside the UI lock.
            call(plan['save_project_url'],{})
            started=threading.Event();release=threading.Event();result=[]
            original=FakeClient.request
            def delayed(self,path,data=None,**kwargs):
                if path=='/publications/commit' or (path=='/publications/begin' and (data or {}).get('metadata_only')):
                    started.set();assert release.wait(15)
                return original(self,path,data,**kwargs)
            def run():
                try:result.append(publication.synchronize(work))
                finally:
                    from django.db import connections
                    connections.close_all()
            with patch.object(FakeClient,'request',delayed):
                thread=threading.Thread(target=run);thread.start()
                assert started.wait(15)
                other={**identity,'company_id':str(uuid4()),'principal_id':'other-company-user'}
                try:
                    engine.activate({**session,'user':other})
                    assert not SavedProject.objects.exists()
                finally:release.set();thread.join(20)
                assert not thread.is_alive() and result[0]['count']==0
            engine.activate(session);engine.resource('/')
            queued=list(PendingOperation.objects.order_by('created_at'))
            assert SavedProject.objects.get().cloud_status=='synced'
            assert all(company==identity['company_id'] for company,_ in calls)
        def remote(path,data=None,**kwargs):
            if kwargs.get('method')=='DELETE':return {'deleted':True,'projectKey':operation.entity}
            return {**receipts[str(queued[-1].pk)],'revision':receipts[str(queued[-1].pk)]['revision']}
        with patch('android_runtime.cloud.request',side_effect=remote):
            assert call(plan['delete_url'],{})['deleted']
        assert not PdfPlan.objects.filter(pk=plan['id']).exists()
        assert not RemoteReference.objects.filter(pk=operation.entity).exists()
        print('PASS: local save, interrupted transfer, byte-identical retry, receipt, sequential updates, account isolation and published deletion.')
    finally:
        from django.db import connections
        connections.close_all();logging.shutdown()
