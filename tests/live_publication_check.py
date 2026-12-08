"""Use the normal saved login. Create/update/delete only our new temporary fixture."""
import base64,io,json,logging,subprocess,sys,tempfile,time
from pathlib import Path
from uuid import uuid4
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'python'))
from android_runtime import engine,publication
from android_runtime.cloud import SessionClient,CloudError
config=json.loads((ROOT/'web/app-config.json').read_text());config['automaticSync']=False
engine.initialize(str(ROOT/'.private/preview'),json.dumps(config))
if not engine.principal:raise SystemExit('Se necesita el inicio de sesión normal del titular en la vista local.')
client=SessionClient(engine.principal)
fresh=client.request('/auth/session');client.renew({**client.session,**fresh})
engine.resource('/')
from android_runtime.models import PendingOperation,RemoteReference
from mobileApp.models import PdfPlan,SavedProject
from mobileApp.project_views import clear_plan_files
def call(url,data=None):
    result=json.loads(engine.dispatch(json.dumps({'url':url,'method':'POST' if data is not None else 'GET',
        'headers':{'Content-Type':'application/json'},'body':json.dumps(data) if data is not None else ''})))
    assert result['status']<300,(url,result.get('text'))
    return json.loads(result['text'])
plan=None;operation_ids=[];published=None
try:
    title='Validacion temporal Codex '+uuid4().hex[:12]+'.pdf'
    from pypdf import PdfWriter
    pdf=PdfWriter();pdf.add_blank_page(width=600,height=800);stream=io.BytesIO();pdf.write(stream)
    upload_id=uuid4().hex;engine.upload_chunk(upload_id,base64.b64encode(stream.getvalue()).decode())
    imported=json.loads(engine.dispatch(json.dumps({'url':'/api/pdf/plans/import/','method':'POST','multipart':[
        {'name':'file','file':upload_id,'filename':title,'type':'application/pdf'}]})))
    assert imported['status']==201,imported
    data=json.loads(imported['text']);plan=data.get('plan',data)
    call(plan['markers_url'],{'page':1,'x':.2,'y':.3,'label':'Prueba temporal 1'})
    PdfPlan.objects.filter(pk=plan['id']).update(sectors=[{'id':str(uuid4()),'name':'Sector temporal','shape':'rectangle',
        'color':'#dd6600','page':1,'x':250,'y':250,'width':100,'height':100,'rotation':0}])
    work=publication.context()
    request=SessionClient.request
    publish=publication.publish_project
    put_bytes={}
    stages=[]
    def track_request(self,path,*args,**kwargs):
        if '/upload/' in path and kwargs.get('method')=='PUT':
            role=path.rsplit('/',1)[-1]
            put_bytes[role]=put_bytes.get(role,0)+len(kwargs['binary'])
        return request(self,path,*args,**kwargs)
    def track_progress(operation,work,client,progress):
        def report(stage,percent):
            stages.append(stage)
            progress(stage,percent)
        return publish(operation,work,client,report)
    def save():
        call(plan['save_project_url'],{})
        operation=PendingOperation.objects.filter(entity=plan['cloud_key']).latest('created_at');operation_ids.append(str(operation.pk))
        put_bytes.clear();stages.clear()
        with patch.object(SessionClient,'request',track_request),patch.object(publication,'publish_project',track_progress):
            result=publication.synchronize(work,only_ids=[operation.pk])
        operation.refresh_from_db()
        assert operation.state=='done',(result,operation.error)
        return RemoteReference.objects.get(pk=plan['cloud_key']).metadata
    published=save();assert published['source'] and published['workbook']
    assert put_bytes.get('source')==len(stream.getvalue()) and 'pdf' in stages
    print('PASS: new temporary PDF/XLSX registered in Drive and canonical Supabase tables.',flush=True)
    call(plan['markers_url'],{'page':1,'x':.6,'y':.6,'label':'Prueba temporal 2'})
    updated=save()
    assert put_bytes.get('source',0)==0 and 'pdf' not in stages,(put_bytes,stages)
    assert put_bytes.get('workbook',0)>0 and 'excel' in stages and 'database' in stages,(put_bytes,stages)
    assert updated['files']['source']['md5Checksum']==published['files']['source']['md5Checksum']
    print('PASS: update sent 0 PDF bytes; reported Excel and database stages without a PDF stage.',flush=True)
    assert updated['source']==published['source'] and updated['workbook']==published['workbook'],'Updating must preserve both Drive IDs'
    assert updated['revision']!=published['revision']
    with tempfile.TemporaryDirectory(prefix='planos-check-') as directory:
        root=Path(directory)
        client.request('/files/'+updated['source'],output=root/'source.pdf')
        client.request('/files/'+updated['workbook'],output=root/'book.xlsx')
        subprocess.run(['node',str(ROOT/'tests/verify_pwa_fixture.js'),str(ROOT.parent/'proyectomobile/scripts/cloud-workbook.js'),
                        str(root/'book.xlsx'),str(root/'source.pdf'),plan['cloud_key']],check=True)
        from android_runtime.portable import read_manifest
        manifest=read_manifest(root/'book.xlsx',source=root/'source.pdf',project_key=plan['cloud_key'])
        assert len(manifest['markers'])==2 and len(manifest['sectors'])==1
    print('PASS: update kept original file IDs, both buttons and sector; unchanged PWA reader accepts it.',flush=True)
    assert client.request('/publications/commit',{'operation_id':operation_ids[-1]})['revision']==updated['revision']
    deleted=call(plan['delete_url'],{});assert deleted['deleted']
    published=None
    assert all(p['projectKey']!=plan['cloud_key'] for p in client.request('/projects')['projects'])
    assert not PdfPlan.objects.filter(pk=plan['id']).exists()
    print('PASS: temporary project removed from cloud listing, Supabase references and this device.',flush=True)
except Exception as exc:
    print('PRIMARY TEST FAILURE:',type(exc).__name__,str(exc),flush=True)
    raise
finally:
    # Cleanup is limited to the fixture just created by this process.
    if plan and PdfPlan.objects.filter(pk=plan['id']).exists():
        try:
            if published:
                current=client.request('/projects/'+published['source'])
                client.request('/projects/'+published['source'],{'operation_id':str(uuid4()),'base_revision':current['revision']},method='DELETE')
            else:
                for operation_id in operation_ids:
                    try:client.request('/publications/'+operation_id+'/abort',{})
                    except CloudError as error:
                        if error.status not in (404,409):raise
        finally:
            fixture=PdfPlan.objects.get(pk=plan['id']);clear_plan_files('pdf',fixture)
            PendingOperation.objects.filter(entity=plan['cloud_key']).delete()
            RemoteReference.objects.filter(pk=plan['cloud_key']).delete()
    from django.db import connections
    connections.close_all();logging.shutdown()
