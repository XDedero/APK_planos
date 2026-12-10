"""PWA -> local opening regression, using fictitious data and the real PWA writer."""
import base64,io,json,shutil,subprocess,sys,tempfile,time
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile,ZIP_DEFLATED
from contextlib import contextmanager

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'python'))
from android_runtime import engine

@contextmanager
def disposable_device():
    with tempfile.TemporaryDirectory(prefix='planos-opening-') as directory:
        try:
            yield directory
        finally:
            from django.db import connections
            connections.close_all()
            import logging
            logging.shutdown()

with disposable_device() as temporary:
    root=Path(temporary)
    engine.initialize(str(root/'device'),json.dumps({'apiBase':'https://test.supabase.co/functions/v1/mobile-api'}))
    identity={'principal_id':'test-owner','company_id':str(uuid4()),'username':'company_owner','rut':'12345678-5',
              'first_name':'Prueba','last_name':'Local','role':'administrator','primary_administrator':True,
              'company_name':'Empresa ficticia','base_color':'#a04a00'}
    def activate(**changes):
        account={**identity,**changes}
        engine.activate({'user':account,'access_token':'test-personal-session','offline_until':time.time()+86400})
        engine.resource('/')
    activate()
    def call(url,body=None,expected=200):
        response=json.loads(engine.dispatch(json.dumps({'url':url,'method':'POST' if body is not None else 'GET',
                          'headers':{'Content-Type':'application/json'},'body':json.dumps(body) if body is not None else ''})))
        assert response['status']==expected,(url,response)
        return json.loads(response['text']) if 'application/json' in response['headers'].get('Content-Type','') else response

    from pypdf import PdfWriter
    from django.core.files.uploadedfile import SimpleUploadedFile
    from django.core.exceptions import ValidationError
    from mobileApp.models import PdfPlan,PdfMarker,ButtonCategory,PlanWorkbookSheet
    from mobileApp.project_service import export_project
    from mobileApp.plan_workbook import ensure_workbook,initialize_marker,add_listing
    from android_runtime.models import PendingOperation
    from android_runtime.portable import read_manifest
    # A normal expired personal session renews once; server role changes are
    # applied locally before another operation can use the previous authority.
    from android_runtime import cloud
    from urllib.error import HTTPError
    engine.principal['refresh_token']='test-personal-refresh'
    fresh={**engine.principal,'access_token':'new-test-personal-session',
           'user':{**identity,'role':'viewer','primary_administrator':False}}
    attempts=[]
    def fake_urlopen(req,**kwargs):
        path=req.full_url.rsplit('/mobile-api',1)[-1];attempts.append(path)
        if len(attempts)==1:
            raise HTTPError(req.full_url,401,'Expired',{},io.BytesIO(b'{}'))
        return io.BytesIO(json.dumps(fresh if path=='/auth/refresh' else {'projects':[]}).encode())
    with patch('android_runtime.cloud.build_opener') as opener:
        opener.return_value.open.side_effect = fake_urlopen
        assert cloud.request('/projects')=={'projects':[]}
    assert attempts==['/projects','/auth/refresh','/projects']
    assert engine.current_user().app_profile.role=='viewer' and not engine.current_user().is_staff
    activate()

    pdf=PdfWriter();pdf.add_blank_page(width=600,height=800);stream=io.BytesIO();pdf.write(stream)
    source=stream.getvalue();(root/'source.pdf').write_bytes(source)
    plan=PdfPlan.objects.create(name='Prueba de proyecto',size=len(source),pages=[{'width':600,'height':800}],
                               imported_by=engine.current_user(),owner_username='company_owner',
                               sectors=[{'id':str(uuid4()),'name':'Sector A','shape':'rectangle','color':'#d26900',
                                         'page':1,'x':200,'y':300,'width':250,'height':100,'rotation':0}])
    plan.source.save('prueba.pdf',SimpleUploadedFile('prueba.pdf',source))
    category,_=ButtonCategory.objects.get_or_create(name='Motores')
    document=ensure_workbook(plan,engine.current_user())
    add_listing(plan,engine.current_user())
    for index in range(2):
        button=PdfMarker.objects.create(plan=plan,page=1,x=.2+index*.3,y=.3,label=f'Motor {index+1}',category=category,
          button_color='#bf6200',has_area=True,area_radius_x=.04,area_radius_y=.05,area_shape='rectangle',button_scale=.8,
          show_description=True,descriptions=[{'id':'serie','key':'Serie','value':f'Equipo {index+1}'}])
        initialize_marker(button,engine.current_user())
    plan.refresh_from_db()
    archive=export_project('pdf',plan)
    with ZipFile(io.BytesIO(archive)) as z:
        manifest=json.loads(z.read('manifest.json'));base=z.read('workbooks/w1.xlsx')
    (root/'base.xlsx').write_bytes(base)
    (root/'manifest.json').write_text(json.dumps(manifest,ensure_ascii=False),encoding='utf-8')
    key='project_'+uuid4().hex
    subprocess.run(['node',str(ROOT/'tests/attach_pwa_fixture.js'),str(ROOT.parent/'proyectomobile/scripts/cloud-workbook.js'),
                    str(root/'base.xlsx'),str(root/'manifest.json'),str(root/'source.pdf'),key,str(root/'published.xlsx')],check=True)
    assert read_manifest(root/'published.xlsx',source=root/'source.pdf',project_key=key)==manifest
    for wrong_source,wrong_key in [(root/'source.pdf','different-project'),(root/'manifest.json',key)]:
        try:
            read_manifest(root/'published.xlsx',source=wrong_source,project_key=wrong_key)
            raise AssertionError('Mismatched project accepted')
        except ValidationError:
            pass
    with ZipFile(root/'published.xlsx') as original,ZipFile(root/'altered.xlsx','w',ZIP_DEFLATED) as out:
        target=next(name for name in original.namelist() if name.startswith('xl/worksheets/') and name.endswith('.xml'))
        for part in original.infolist():
            data=original.read(part.filename)
            if part.filename==target:data+=b' '
            out.writestr(part,data)
    try:
        read_manifest(root/'altered.xlsx',source=root/'source.pdf',project_key=key)
        raise AssertionError('Changed workbook accepted')
    except ValidationError:
        pass

    item={'id':'test-cloud-pdf','projectKey':key,'kind':'pdf','name':plan.name,'source':'test-source',
          'workbook':'test-workbook','owner_username':'company_owner','revision':'r1','can_edit':True}
    transfers=[]
    embedded=True
    partial_metadata=False
    def remote(path,data=None,**options):
        if path.split('?', 1)[0]=='/projects/test-cloud-pdf':return item.copy()
        if path=='/projects/test-cloud-pdf/metadata':
            assert not embedded,'Embedded manifest must remain authoritative'
            sheets = manifest['sheets']
            if partial_metadata:
                sheets = [{'name': row['name'], 'is_primary': row['is_primary']}
                          for row in sheets]
            return {'name':plan.name,'plan_mode':manifest['workbook_mode'],'markers':manifest['markers'],
                    'display_settings':manifest['display_settings'],'sectors':manifest['sectors'],'sheets':sheets}
        if path in ('/files/test-source','/files/test-workbook'):
            file=root/('source.pdf' if path.endswith('source') else 'published.xlsx' if embedded else 'base.xlsx')
            shutil.copyfile(file,options['output']);transfers.append(path);return {}
        raise AssertionError(path)
    with patch('android_runtime.cloud.request',side_effect=remote),patch('android_runtime.sync.request',side_effect=remote):
        response=call('/api/projects/cloud/test-cloud-pdf/open/',{})
        opened=response['plan'];assert opened['permissions']['can_assign']
        assert len(opened['markers'])==2 and opened['sectors']==manifest['sectors']
        current=PdfPlan.objects.get(pk=opened['id'])
        assert bytes(current.workbook.content)==(root/'published.xlsx').read_bytes()
        assert current.workbook.plan_sheets.count()==len(manifest['sheets'])
        for original,restored in zip(manifest['markers'],current.markers.order_by('id')):
            assert restored.sheet_name==original['sheet'] and restored.category.name=='Motores'
            assert restored.button_color==original['button_color'] and restored.descriptions==original['descriptions']
            assert restored.area_shape==original['area_shape'] and restored.button_scale==original['button_scale']
        transfer_count=len(transfers)
        assert call('/api/projects/cloud/test-cloud-pdf/open/',{})['plan']['id']==opened['id']
        assert len(transfers)==transfer_count,'Reopening should reuse the valid device copy'
        assert PendingOperation.objects.count()==0,'Opening must not enqueue cloud changes'

        # Legacy pairs recover real metadata, not a blank surrogate project.
        embedded=False;item['projectKey']='legacy_'+uuid4().hex;item['revision']='legacy-r1'
        legacy=call('/api/projects/cloud/test-cloud-pdf/open/',{})['plan']
        assert len(legacy['markers'])==2 and legacy['sectors']==manifest['sectors']
        assert bytes(PdfPlan.objects.get(pk=legacy['id']).workbook.content)==base

        partial_metadata=True;item['projectKey']='partial_'+uuid4().hex;item['revision']='partial-r1'
        partial=call('/api/projects/cloud/test-cloud-pdf/open/',{})['plan']
        restored=PdfPlan.objects.get(pk=partial['id'])
        assert restored.workbook.plan_sheets.get(is_primary=True).is_listing
        assert [button['sheet_name'] for button in partial['markers']]==[button['sheet'] for button in manifest['markers']]

        # Published data opens for readers, while mutations remain denied.
        embedded=True;item['projectKey']=key;item['can_edit']=False
        for role in ('viewer','worker'):
            activate(principal_id='test-'+role,username='unassigned-'+role,role=role,primary_administrator=False)
            read=call('/api/projects/cloud/test-cloud-pdf/open/',{})['plan']
            assert not read['permissions']['can_assign']
            assert read['markers'][0]['category_name']=='Motores'
            call(read['markers_url'],{'page':1,'x':.5,'y':.5},expected=403)
            call(read['sectors_url'],{'sectors':[]},expected=403)
            assert call(read['workbook']['metadata_url'])['sheets']
        # Reopening after a local save never marks pending or matched revisions stale, while real remote updates refresh.
        activate()
        from urllib.parse import quote
        from android_runtime.models import RemoteReference
        PdfPlan.objects.filter(pk=opened['id']).update(cloud_origin='test-cloud-pdf', cloud_key=key)
        saved_at = call(opened['save_project_url'], {})['saved_at']
        PendingOperation.objects.filter(entity=key).update(state='pending')
        transfers_before = len(transfers)
        item['revision'] = 'r2-pending-upload'
        pending_version = call(f"{opened['version_url']}?version={quote(saved_at, safe='')}")
        assert not pending_version['remote'] and not pending_version['stale'], pending_version
        refreshed_pending = call(opened['refresh_url'], {})
        assert len(transfers) == transfers_before and refreshed_pending['plan']['id'] == opened['id']

        PendingOperation.objects.filter(entity=key).update(state='done')
        RemoteReference.objects.update_or_create(pk=key, defaults={'revision': 'r2-matched', 'metadata': item})
        item['revision'] = 'r2-matched'
        matched_version = call(f"{opened['version_url']}?version={quote(saved_at, safe='')}")
        assert not matched_version['remote'] and not matched_version['stale'], matched_version
        refreshed_matched = call(opened['refresh_url'], {})
        assert len(transfers) == transfers_before and refreshed_matched['plan']['id'] == opened['id']

        item['revision'] = 'r3-changed'
        changed_version = call(f"{opened['version_url']}?version={quote(saved_at, safe='')}")
        assert changed_version['remote'] and changed_version['stale'], changed_version
        refreshed_changed = call(opened['refresh_url'], {})
        assert len(transfers) > transfers_before and refreshed_changed['plan']['cloud_origin'] == 'test-cloud-pdf', (
            len(transfers), transfers_before, refreshed_changed['plan']['id'], refreshed_changed['plan'].get('cloud_origin')
        )
    print('PASS: PWA envelope and exact XLSX bytes; buttons, descriptions, categories, sectors and sheet links preserved.')
    print('PASS: mismatched PDF/project/XLSX rejected; legacy metadata restored; repeated opening reuses device cache.')
    print('PASS: viewer and unassigned worker can read, cannot change buttons or sectors; no cloud writes queued.')
    print('PASS: project_version and refresh_project avoid false stale warnings and redundant cloud downloads.')
