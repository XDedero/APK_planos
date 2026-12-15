"""Device outbox: bounded transfers, isolated account, confirmed server receipt."""
from collections import OrderedDict
import copy,hashlib,json,logging,shutil,tempfile,threading,zipfile
from pathlib import Path
from django.db.models import Q
from .cloud import CloudError,SessionClient

def invalidate_cloud_cache(media_root):
    if not media_root:
        return
    try:
        (Path(media_root).parent / 'cloud-projects.json').unlink(missing_ok=True)
    except OSError:
        pass

_running=threading.Lock()
_wake=threading.Event()
_thread=None

def context():
    from . import engine
    from django.db import connections
    with engine.lock:
        if not engine.principal:return None
        directory=engine.active_directory.resolve()
        alias='publication_'+hashlib.sha256(str(directory).encode()).hexdigest()[:20]
        if alias not in connections.databases:
            settings=copy.deepcopy(connections['default'].settings_dict)
            settings['NAME']=str(directory/'db.sqlite3')
            connections.databases[alias]=settings
        return {'alias':alias,'media':directory/'media','session':copy.deepcopy(engine.principal)}

def schedule(force=False):
    from . import engine
    global _thread
    if not force and not engine.config.get('automaticSync',False):return
    _wake.set()
    with engine.lock:
        if _thread is None or not _thread.is_alive():
            _thread=threading.Thread(target=_loop,name='device-publication',daemon=True)
            _thread.start()

def _loop():
    failure_streak = 0
    while _wake.wait(30):
        _wake.clear()
        try:
            result=synchronize()
            if result.get('retry'):
                if result.get('syncing'):
                    delay = 1.5
                else:
                    failure_streak += 1
                    delay = (2, 5, 15, 30)[min(failure_streak - 1, 3)]
                # The event can interrupt the retry delay when a new save arrives.
                _wake.wait(delay);_wake.set()
            else:
                failure_streak = 0
        except Exception:
            logging.getLogger(__name__).exception('Background publication failed')
            failure_streak += 1
            delay = (2, 5, 15, 30)[min(failure_streak - 1, 3)]
            _wake.wait(delay);_wake.set()
        finally:
            from django.db import connections
            connections.close_all()

def synchronize(work=None,only_ids=None):
    if not _running.acquire(blocking=False):return {'retry':True,'syncing':True,'message':'Hay una transferencia en curso.'}
    try:return _synchronize(work or context(),only_ids)
    finally:_running.release()

def _synchronize(work,only_ids):
    from .models import PendingOperation,RemoteReference
    from mobileApp.models import SavedProject,PdfPlan
    if not work:return {'retry':False,'count':0,'message':'Inicia sesión para sincronizar.'}
    alias=work['alias'];client=SessionClient(work['session'])
    pending=PendingOperation.objects.using(alias).publishable()
    # Recover the one deliberately disabled rollout state from the old prototype.
    pending.filter(state='conflict',error__contains='publicación se habilitará').update(state='pending',error='')
    queue=pending.exclude(state__in=['done','conflict'])
    if only_ids is not None:queue=queue.filter(pk__in=only_ids)
    blocked=set()
    for operation in list(queue.order_by('created_at')[:50]):
        operation.refresh_from_db(using=alias)
        if operation.state in ('done','conflict'):continue
        if operation.entity in blocked:continue
        identity=client.session['user']
        if (operation.payload.get('company_id')!=identity['company_id']
                or operation.payload.get('principal_id')!=identity['principal_id']):
            operation.state='conflict';operation.error='Estos cambios pertenecen a otra cuenta.'
            operation.save(using=alias,update_fields=['state','error']);blocked.add(operation.entity);continue
        target=(SavedProject.objects.using(alias).filter(pk=operation.payload.get('saved_id'),saved_at=operation.payload.get('saved_at'))
                if operation.kind=='project' else SavedProject.objects.using(alias).none())
        if operation.kind=='project' and operation.payload.get('live') and operation.state=='pending' and operation.attempts==0:
            newer_live=any(
                later.payload.get('live')
                and later.payload.get('company_id')==identity['company_id']
                and later.payload.get('principal_id')==identity['principal_id']
                for later in pending.filter(
                    entity=operation.entity,kind='project',state='pending',created_at__gt=operation.created_at
                ).only('pk','payload')
            )
            if newer_live:
                if pending.filter(pk=operation.pk,state='pending').update(state='done',error='Agrupado con guardado más reciente.'):
                    target.update(cloud_status='pending',cloud_stage='queued',cloud_progress=10)
                    continue
        from django.db.models import F
        claimed=pending.filter(pk=operation.pk,state__in=['pending','uploading']).update(
            state='uploading',attempts=F('attempts')+1,error='')
        if not claimed:continue
        operation.refresh_from_db(using=alias)
        target=(SavedProject.objects.using(alias).filter(pk=operation.payload.get('saved_id'),saved_at=operation.payload.get('saved_at'))
                if operation.kind=='project' else SavedProject.objects.using(alias).none())
        def progress(stage,percent):
            target.update(cloud_status='pending',cloud_stage=stage,cloud_progress=percent,cloud_error='')
        try:
            if operation.kind in ('maintenance', 'repair'):
                if operation.kind == 'maintenance':
                    from .inbox import send_report
                    send_report(operation, work, client)
                    references = operation.payload['images']
                else:
                    from .inbox import send_repair_report
                    send_repair_report(operation, work, client)
                    references = [photo['path'] for photo in operation.payload['photos']]
                operation.state = 'done'
                operation.error = ''
                operation.save(using=alias, update_fields=['state', 'error'])
                for reference in references:
                    path = (work['media'] / reference).resolve()
                    if path.is_relative_to(work['media'].resolve() / 'reports'):
                        try:
                            path.unlink(missing_ok=True)
                        except OSError:
                            pass
                continue
            if operation.kind == 'inbox_dismiss':
                try:
                    client.request(f"/inbox/dismiss/{operation.payload['notice_id']}", {}, timeout=15)
                except CloudError as exc:
                    if exc.status not in (404, 409):
                        raise
                operation.state = 'done'
                operation.error = ''
                operation.save(using=alias, update_fields=['state', 'error'])
                continue
            if operation.kind!='project':raise CloudError('Esta sincronización no es un guardado de plano. Se conserva pendiente para revisar su adaptación.',409)
            receipt=publish_project(operation,work,client,progress,first_attempt=(operation.attempts<=1))
            prior_ref=RemoteReference.objects.using(alias).filter(pk=operation.entity).first()
            merged_meta=dict(prior_ref.metadata or {}) if prior_ref and isinstance(prior_ref.metadata,dict) else {}
            merged_meta.update(receipt)
            receipt_files=receipt.get('files') or {}
            src_info=receipt_files.get('source') or {}
            wb_info=receipt_files.get('workbook') or {}
            if src_info.get('md5Checksum'):merged_meta['source_md5']=src_info['md5Checksum']
            if src_info.get('size'):merged_meta['source_size']=int(src_info['size'])
            if wb_info.get('md5Checksum'):merged_meta['workbook_md5']=wb_info['md5Checksum']
            RemoteReference.objects.using(alias).update_or_create(pk=operation.entity,defaults={'revision':receipt['revision'],'metadata':merged_meta})
            target.update(cloud_status='synced',cloud_stage='done',cloud_progress=100,cloud_error='',cloud_receipt=receipt)
            PdfPlan.objects.using(alias).filter(
                Q(pk=operation.payload['plan_id']) | Q(draft_of_id=operation.payload['plan_id'])
            ).update(cloud_origin=receipt['source'], cloud_workbook_version=receipt['workbook']+':'+receipt['revision'])
            # Saves made while this immutable snapshot was uploading form a chain.
            for later in pending.filter(entity=operation.entity,state='pending',created_at__gt=operation.created_at):
                if later.payload.get('base_revision')==operation.payload.get('base_revision'):
                    later.payload={**later.payload,'base_revision':receipt['revision']}
                    later.save(using=alias,update_fields=['payload'])
            operation.state='done';operation.error=''
            operation.save(using=alias,update_fields=['state','error'])
            invalidate_cloud_cache(work['media'])
        except CloudError as exc:
            detail=str(exc).strip()
            if exc.status==409 and 'otro usuario' not in detail.lower() and 'nube' not in detail.lower():
                message=(f'Otro usuario guardó cambios más recientes en la nube ({detail}). Tu copia local se conserva para no sobrescribir su trabajo.'
                         if detail else 'Otro usuario guardó cambios más recientes en la nube. Tu copia local se conserva para no sobrescribir su trabajo.')
            else:
                message=detail
            operation.state='conflict' if exc.status in (400,403,404,409) else 'pending'
            operation.error=message[:240]
            operation.save(using=alias,update_fields=['state','error'])
            target.update(cloud_status='error',cloud_error=message[:500],cloud_stage='error')
            blocked.add(operation.entity)
            if operation.state=='pending':break
        except Exception:
            logging.getLogger(__name__).exception('Could not complete saved project publication')
            operation.state='pending';operation.error='No se pudo completar el envío. El guardado local se conserva y se reintentará.'
            operation.save(using=alias,update_fields=['state','error'])
            target.update(cloud_status='error',cloud_error=operation.error,cloud_stage='error');break
    outstanding=pending.exclude(state='done')
    if only_ids is not None:outstanding=outstanding.filter(pk__in=only_ids)
    return {'retry':outstanding.filter(state__in=['pending','uploading']).exists(),'count':outstanding.count(),
            'message':'Sincronización completada.' if not outstanding.exists() else 'Los cambios pendientes se conservan en este dispositivo.'}

_SOURCE_META_LOCK=threading.Lock()
_SOURCE_META_CACHE=OrderedDict()

def _file_hashes(path):
    sha=hashlib.sha256()
    md5=hashlib.md5()
    size=0
    with path.open('rb') as stream:
        while chunk:=stream.read(256*1024):
            sha.update(chunk)
            md5.update(chunk)
            size+=len(chunk)
    return {'size':size,'sha256':sha.hexdigest(),'md5':md5.hexdigest()}

def publish_project(operation,work=None,client=None,progress=lambda *_:None,first_attempt=False):
    from .portable import attach_manifest
    from mobileApp.project_service import validate_pdf_source
    work=work or context();client=client or SessionClient(work['session']);payload=operation.payload
    progress('preparing',10)
    media=Path(work['media']).resolve();archive=(media/payload['content']).resolve()
    if not archive.is_relative_to(media):raise CloudError('La referencia del archivo local no es válida.',400)
    with archive.open('rb') as stream:
        if archive.stem!=hashlib.file_digest(stream,'sha256').hexdigest():raise CloudError('La copia local no supera la comprobación de integridad.',400)
    with tempfile.TemporaryDirectory(prefix='planos-transfer-') as temporary:
        root=Path(temporary)
        with zipfile.ZipFile(archive) as package:
            manifest=json.loads(package.read('manifest.json'))
            if manifest.get('kind')!='pdf':raise CloudError('La publicación de DXF se debe validar en una etapa aparte. La copia local se conserva.',409)
            book_path=root/'book.xlsx'
            with package.open('workbooks/w1.xlsx') as src_book,book_path.open('wb') as out_book:
                shutil.copyfileobj(src_book,out_book)
            source_zip=package.getinfo(manifest['source'])
            cache_key=(operation.entity,source_zip.CRC,source_zip.file_size)
            with _SOURCE_META_LOCK:
                cached_source=_SOURCE_META_CACHE.get(cache_key)
                if cached_source is not None:
                    _SOURCE_META_CACHE.move_to_end(cache_key)
            source_path=root/'source.pdf'
            if cached_source is not None:
                source_info=dict(cached_source['info'])
                pages=cached_source['pages']
            else:
                with package.open(source_zip) as src_pdf,source_path.open('wb') as out_pdf:
                    shutil.copyfileobj(src_pdf,out_pdf)
                source_info=_file_hashes(source_path)
                pages=validate_pdf_source(source_path.read_bytes())
                with _SOURCE_META_LOCK:
                    _SOURCE_META_CACHE[cache_key]={'info':dict(source_info),'pages':pages}
                    if len(_SOURCE_META_CACHE)>16:_SOURCE_META_CACHE.popitem(last=False)
        attach_manifest(book_path,manifest,source_path,operation.entity,source_sha256=source_info['sha256'])
        book_info=_file_hashes(book_path)
        begin=client.request('/publications/begin',{'protocol':2,'operation_id':str(operation.pk),'project_key':operation.entity,
            'base_revision':payload.get('base_revision',''),'name':payload['name'],'kind':payload['kind'],
            **({'edit_sector_id': payload['edit_sector_id']} if payload.get('edit_sector_id') else {}),
            'manifest':manifest,'pages':pages,'files':{'source':source_info,'workbook':book_info}})
        if begin.get('committed'):return begin['receipt']
        skip_source=bool(payload.get('base_revision'))
        resume_upload=not first_attempt or bool(begin.get('resumed'))
        if not skip_source:
            if not source_path.exists():
                with zipfile.ZipFile(archive) as package,package.open(manifest['source']) as src_pdf,source_path.open('wb') as out_pdf:
                    shutil.copyfileobj(src_pdf,out_pdf)
            upload_file(begin,'source',source_path,client,lambda ratio:progress('pdf',int(15+ratio*35)),resume=resume_upload)
        upload_file(begin,'workbook',book_path,client,lambda ratio:progress('excel',int((50 if not skip_source else 20)+ratio*(35 if not skip_source else 65))),resume=resume_upload)
        progress('database',95)
        return client.request('/publications/commit',{'operation_id':str(operation.pk)})

def upload_file(begin,role,path,client,progress=lambda *_:None,*,resume=True):
    route='/publications/'+str(begin['operation_id'])+'/upload/'+role
    size=path.stat().st_size
    if resume:
        status=client.request(route)
        offset=status['offset']
    else:
        offset=0
    if not isinstance(offset,int) or not 0<=offset<=size:raise CloudError('El bloque confirmado de la subida no es válido.',409)
    if offset==size:return
    progress(offset/size)
    with path.open('rb') as source:
        while offset<size:
            source.seek(offset);chunk=source.read(min(512*1024,size-offset))
            result=client.request(route,method='PUT',binary=chunk,content_type='application/octet-stream',
                extra_headers={'Content-Range':f'bytes {offset}-{offset+len(chunk)-1}/{size}'})
            next_offset=result.get('offset')
            if not isinstance(next_offset,int) or not offset<next_offset<=size:raise CloudError('La transferencia no confirmó el avance esperado. Se reintentará.',503)
            offset=next_offset;progress(offset/size)
