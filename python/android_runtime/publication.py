"""Device outbox: bounded transfers, isolated account, confirmed server receipt."""
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import copy,hashlib,json,logging,shutil,tempfile,threading,zipfile
from pathlib import Path
from uuid import uuid4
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
    heal_qs=pending.filter(kind='project',state='conflict',error__icontains='ya tiene otro contenido')
    if only_ids is not None:heal_qs=heal_qs.filter(pk__in=only_ids)
    for stuck in list(heal_qs):
        retry_op_attempts=int((stuck.payload or {}).get('retry_op_attempts') or 0)
        if retry_op_attempts>=3:continue
        prev_op_id=str((stuck.payload or {}).get('cloud_operation_id') or stuck.pk)
        stuck.payload={
            **(stuck.payload or {}),
            'cloud_operation_id':str(uuid4()),
            'supersedes_operation_id':prev_op_id,
            'retry_op_attempts':retry_op_attempts+1,
        }
        stuck.state='pending'
        stuck.error=''
        stuck.save(using=alias,update_fields=['payload','state','error'])
        SavedProject.objects.using(alias).filter(
            pk=stuck.payload.get('saved_id'),saved_at=stuck.payload.get('saved_at')
        ).update(cloud_status='pending',cloud_stage='preparing',cloud_progress=10,cloud_error='')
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
            loop_idx=0
            while True:
                pub_meta={}
                attempt_first=(operation.attempts<=1) if loop_idx==0 else True
                try:
                    receipt=publish_project(operation,work,client,progress,first_attempt=attempt_first,out_meta=pub_meta)
                    break
                except CloudError as first_exc:
                    err_lower=str(first_exc).lower()
                    retry_op_attempts=int(operation.payload.get('retry_op_attempts') or 0)
                    is_content_mismatch=(
                        first_exc.status==409
                        and ('ya tiene otro contenido' in err_lower
                             or ('expir' in err_lower and not operation.payload.get('base_revision')))
                    )
                    if is_content_mismatch and retry_op_attempts<3:
                        prev_op_id=str(operation.payload.get('cloud_operation_id') or operation.pk)
                        operation.payload={
                            **operation.payload,
                            'cloud_operation_id':str(uuid4()),
                            'supersedes_operation_id':prev_op_id,
                            'retry_op_attempts':retry_op_attempts+1,
                        }
                        operation.error=''
                        operation.save(using=alias,update_fields=['payload','error'])
                        loop_idx+=1
                        continue
                    is_cloud_drift=(
                        first_exc.status==409
                        and ('cambió en la nube' in err_lower
                             or 'cambió antes de iniciar la subida' in err_lower
                             or 'el registro del proyecto cambió' in err_lower)
                    )
                    if not is_cloud_drift or int(operation.payload.get('rebase_attempts') or 0)>=4:
                        raise
                    rebased=_try_rebase_project_operation(operation,work,client,alias,progress)
                    if not rebased:
                        raise
                    operation.refresh_from_db(using=alias)
                    target=(SavedProject.objects.using(alias).filter(pk=operation.payload.get('saved_id'),saved_at=operation.payload.get('saved_at'))
                            if operation.kind=='project' else SavedProject.objects.using(alias).none())
                    loop_idx+=1
                    continue
            prior_ref=RemoteReference.objects.using(alias).filter(pk=operation.entity).first()
            merged_meta=dict(prior_ref.metadata or {}) if prior_ref and isinstance(prior_ref.metadata,dict) else {}
            merged_meta.update(receipt)
            receipt_files=receipt.get('files') or {}
            src_info=receipt_files.get('source') or {}
            wb_info=receipt_files.get('workbook') or {}
            if src_info.get('md5Checksum'):merged_meta['source_md5']=str(src_info['md5Checksum']).lower()
            if src_info.get('sha256Checksum'):merged_meta['source_sha256']=str(src_info['sha256Checksum']).lower()
            elif pub_meta.get('source_sha256'):merged_meta['source_sha256']=str(pub_meta['source_sha256']).lower()
            if src_info.get('size'):merged_meta['source_size']=int(src_info['size'])
            if wb_info.get('md5Checksum'):merged_meta['workbook_md5']=str(wb_info['md5Checksum']).lower()
            if wb_info.get('md5Checksum') and wb_info.get('sha256Checksum') and wb_info.get('size'):
                merged_meta['remote_workbook_info']={
                    'size':int(wb_info['size']),
                    'md5':str(wb_info['md5Checksum']).lower(),
                    'sha256':str(wb_info['sha256Checksum']).lower(),
                }
            elif isinstance(pub_meta.get('remote_workbook_info'),dict):
                merged_meta['remote_workbook_info']=dict(pub_meta['remote_workbook_info'])
            if pub_meta.get('local_workbook_sha256'):
                merged_meta['local_workbook_sha256']=str(pub_meta['local_workbook_sha256']).lower()
            if pub_meta.get('source_name'):
                merged_meta['source_name']=pub_meta['source_name']
            if receipt.get('metadata_revision'):
                merged_meta['metadata_revision']=receipt['metadata_revision']
            if receipt.get('live_revision'):
                merged_meta['live_revision']=receipt['live_revision']
            if receipt.get('content_revision'):
                merged_meta['content_revision']=receipt['content_revision']
            if pub_meta.get('sync_base'):merged_meta['sync_base']=pub_meta['sync_base']
            RemoteReference.objects.using(alias).update_or_create(pk=operation.entity,defaults={'revision':receipt['revision'],'metadata':merged_meta})
            target.update(cloud_status='synced',cloud_stage='done',cloud_progress=100,cloud_error='',cloud_receipt=receipt)
            PdfPlan.objects.using(alias).filter(
                Q(pk=operation.payload['plan_id']) | Q(draft_of_id=operation.payload['plan_id'])
            ).update(cloud_origin=receipt['source'], cloud_workbook_version=receipt['workbook']+':'+receipt['revision'])
            # Saves made while this immutable snapshot was uploading form a chain.
            for later in pending.filter(entity=operation.entity,state='pending',created_at__gt=operation.created_at):
                if later.payload.get('base_revision')==operation.payload.get('base_revision'):
                    prev_later_op_id=str(later.payload.get('cloud_operation_id') or later.pk)
                    updated_payload={
                        **later.payload,
                        'base_revision':receipt['revision'],
                        'cloud_operation_id':str(uuid4()),
                        'supersedes_operation_id':prev_later_op_id,
                    }
                    if receipt.get('metadata_revision'):
                        updated_payload['base_metadata_revision']=receipt['metadata_revision']
                    later.payload=updated_payload
                    later.save(using=alias,update_fields=['payload'])
            operation.state='done';operation.error=''
            operation.save(using=alias,update_fields=['state','error'])
            invalidate_cloud_cache(work['media'])
        except CloudError as exc:
            detail=str(exc).strip()
            retry_op_attempts=int(operation.payload.get('retry_op_attempts') or 0)
            is_expired_new_import=(
                exc.status==409
                and not operation.payload.get('base_revision')
                and ('expir' in detail.lower() or 'cambió en la nube' in detail.lower())
                and retry_op_attempts<3
            )
            if is_expired_new_import:
                operation.payload={
                    **operation.payload,
                    'cloud_operation_id':str(uuid4()),
                    'retry_op_attempts':retry_op_attempts+1,
                }
                operation.state='pending'
                operation.error='Reintentando subida con una nueva sesión…'
                operation.save(using=alias,update_fields=['payload','state','error'])
                target.update(cloud_status='pending',cloud_stage='preparing',cloud_progress=10,cloud_error='')
                blocked.add(operation.entity)
                continue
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
            if operation.state=='pending' and (exc.status==401 or 'sin conexión con la nube' in detail.lower()):
                break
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

def _try_rebase_project_operation(operation, work, client, alias, progress):
    """Attempt a collision-free 3-way rebase onto the latest cloud revision."""
    from django.db import connections, transaction
    from django.utils import timezone
    from mobileApp.file_content import write_content
    from mobileApp.models import PdfPlan, SavedProject
    from mobileApp.project_service import build_project_manifest, open_plan_source
    from . import engine
    from .models import RemoteReference
    from .sync import fetch_project_update, merge_project_conflict
    from .views import _apply_remote_live_snapshot, _open_project_lock

    logger = logging.getLogger(__name__)
    payload = operation.payload or {}
    prior_ref = RemoteReference.objects.using(alias).filter(pk=operation.entity).first()
    if prior_ref is None or not isinstance(prior_ref.metadata, dict):
        return False
    base_snapshot = prior_ref.metadata.get('sync_base')
    if not isinstance(base_snapshot, dict):
        return False
    plan = PdfPlan.objects.using(alias).select_related('workbook').filter(
        pk=payload.get('plan_id'), draft_of__isnull=True,
    ).first()
    if plan is None:
        return False
    cloud_id = prior_ref.metadata.get('id') or prior_ref.metadata.get('source') or plan.cloud_origin
    if not cloud_id:
        return False

    media = Path(work['media']).resolve()
    is_manifest_v1 = payload.get('snapshot_format') == 'manifest_v1' and bool(payload.get('manifest_ref'))
    try:
        if is_manifest_v1:
            manifest_path = (media / payload['manifest_ref']).resolve()
            wb_path = (media / payload['workbook_ref']).resolve()
            if (not manifest_path.is_relative_to(media) or not manifest_path.is_file()
                    or not wb_path.is_relative_to(media) or not wb_path.is_file()):
                return False
            local_manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
            if local_manifest.get('kind') != 'pdf':
                return False
            local_book_bytes = wb_path.read_bytes()
            src_name = str(payload.get('source_name') or '')
            src_path_local = (media / src_name).resolve() if src_name else None
            if src_path_local is not None and src_path_local.is_relative_to(media) and src_path_local.is_file():
                local_source_info = _file_hashes(src_path_local)
            elif (prior_ref.metadata.get('source_md5') and prior_ref.metadata.get('source_sha256')
                  and int(prior_ref.metadata.get('source_size') or 0) == int(payload.get('source_size') or -1)):
                local_source_info = {
                    'size': int(prior_ref.metadata['source_size']),
                    'md5': str(prior_ref.metadata['source_md5']).lower(),
                    'sha256': str(prior_ref.metadata['source_sha256']).lower(),
                }
            else:
                with tempfile.TemporaryDirectory(prefix='planos-rebase-src-') as src_tmp:
                    src_path = Path(src_tmp) / 'source.pdf'
                    with open_plan_source('pdf', plan) as src_stream, src_path.open('wb') as out_stream:
                        shutil.copyfileobj(src_stream, out_stream)
                    local_source_info = _file_hashes(src_path)
        else:
            archive = (media / payload['content']).resolve()
            if not archive.is_relative_to(media) or not archive.is_file():
                return False
            with zipfile.ZipFile(archive) as package:
                local_manifest = json.loads(package.read('manifest.json'))
                if local_manifest.get('kind') != 'pdf':
                    return False
                local_book_bytes = package.read('workbooks/w1.xlsx')
                with tempfile.TemporaryDirectory(prefix='planos-rebase-src-') as src_tmp:
                    src_path = Path(src_tmp) / 'source.pdf'
                    with package.open(local_manifest['source']) as src_stream, src_path.open('wb') as out_stream:
                        shutil.copyfileobj(src_stream, out_stream)
                    local_source_info = _file_hashes(src_path)
    except (zipfile.BadZipFile, KeyError, ValueError, OSError):
        logger.warning('Auto-rebase skipped: unreadable local snapshot for %s', operation.entity, exc_info=True)
        return False

    try:
        remote_item = client.request('/projects/' + cloud_id, timeout=15)
    except CloudError:
        return False
    if not remote_item or not remote_item.get('can_edit'):
        return False
    remote_rev = remote_item.get('revision') or ''
    remote_meta_rev = str(remote_item.get('metadata_revision') or '')
    same_rev = bool(remote_rev and remote_rev == payload.get('base_revision'))
    same_meta = (not remote_meta_rev) or (remote_meta_rev == str(payload.get('base_metadata_revision') or ''))
    if not remote_rev or (same_rev and same_meta):
        return False
    remote_src_meta = remote_item.get('sourceMetadata') or {}
    remote_src_md5 = str(remote_item.get('source_md5') or remote_src_meta.get('md5Checksum') or '').lower()
    remote_src_size = int(remote_item.get('source_size') or remote_src_meta.get('size') or 0)
    if remote_src_md5 and remote_src_md5 != local_source_info['md5']:
        return False
    if remote_src_size and remote_src_size != local_source_info['size']:
        return False

    progress('preparing', 15)
    with tempfile.TemporaryDirectory(prefix='planos-rebase-') as tmp:
        try:
            update_meta = fetch_project_update(
                remote_item, tmp, previous=plan, reference=prior_ref, client=client.request,
            )
        except Exception:
            logger.warning('Auto-rebase fetch failed for %s', operation.entity, exc_info=True)
            return False
        if update_meta.get('source_bytes') is not None:
            return False
        remote_manifest = update_meta.get('manifest')
        remote_book_bytes = update_meta.get('book_bytes')
        if remote_book_bytes is None:
            if not plan.workbook_id:
                return False
            try:
                remote_book_bytes = bytes(plan.workbook.content)
            except OSError:
                return False

    merged = merge_project_conflict(
        base_snapshot, local_manifest, local_book_bytes, remote_manifest, remote_book_bytes,
        edit_sector_id=payload.get('edit_sector_id', ''),
    )
    if merged is None:
        return False
    merged_manifest, merged_book_bytes = merged

    directory = media.parent
    try:
        with engine.account_scope(directory) as active:
            if not active:
                return False
            try:
                with _open_project_lock(operation.entity), transaction.atomic():
                    fresh_plan = PdfPlan.objects.select_for_update().filter(
                        pk=plan.pk, draft_of__isnull=True,
                    ).first()
                    user = engine.current_user()
                    if fresh_plan is None or user is None:
                        return False
                    _apply_remote_live_snapshot(
                        fresh_plan, remote_item, merged_manifest, None, merged_book_bytes, user,
                        source_md5=local_source_info['md5'],
                        source_size=local_source_info['size'],
                        workbook_md5='',
                        allow_unsynced=True,
                    )
                    fresh_plan.refresh_from_db()
                    new_manifest, new_doc, _ = build_project_manifest(fresh_plan)
                    new_manifest_ref = write_content(json.dumps(new_manifest, ensure_ascii=False).encode('utf-8'), 'json')
                    new_wb_ref = new_doc.__dict__.get('content') or ''
                    if not isinstance(new_wb_ref, str) or not new_wb_ref:
                        new_wb_ref = write_content(bytes(new_doc.content), 'xlsx')
                    wb_stem = Path(new_wb_ref).stem.lower()
                    new_wb_sha256 = wb_stem if len(wb_stem) == 64 else hashlib.sha256(bytes(new_doc.content)).hexdigest()
                    saved_row = SavedProject.objects.filter(pk=payload.get('saved_id')).first()
                    if saved_row is not None:
                        saved_row.name = fresh_plan.name
                        saved_row.content = ''
                        saved_row.saved_at = timezone.now()
                        saved_row.cloud_status = 'pending'
                        saved_row.cloud_stage = 'preparing'
                        saved_row.cloud_progress = 20
                        saved_row.cloud_error = ''
                        saved_row._skip_cloud_queue = True
                        saved_row.save()
                        new_saved_at = saved_row.saved_at.isoformat()
                    else:
                        new_saved_at = payload.get('saved_at', '')
                    operation.payload = {
                        **payload,
                        'name': fresh_plan.name,
                        'content': '',
                        'snapshot_format': 'manifest_v1',
                        'manifest_ref': new_manifest_ref,
                        'workbook_ref': new_wb_ref,
                        'workbook_sha256': new_wb_sha256,
                        'workbook_id': new_doc.pk,
                        'workbook_revision': new_doc.revision,
                        'source_name': fresh_plan.source.name if fresh_plan.source else '',
                        'source_size': int(fresh_plan.size or 0),
                        'pages': list(fresh_plan.pages or []),
                        'saved_at': new_saved_at,
                        'base_revision': remote_rev,
                        'base_metadata_revision': str(remote_item.get('metadata_revision') or ''),
                        'supersedes_operation_id': str(payload.get('cloud_operation_id') or operation.pk),
                        'cloud_operation_id': str(uuid4()),
                        'rebase_attempts': int(payload.get('rebase_attempts') or 0) + 1,
                    }
                    operation.error = ''
                    operation.save(using='default', update_fields=['payload', 'error'])
            finally:
                connections.close_all()
    except Exception:
        logger.warning('Auto-rebase apply failed for %s', operation.entity, exc_info=True)
        return False
    logger.info('Auto-rebase succeeded for %s onto %s', operation.entity, remote_rev)
    return True


def _verify_hashed_file(path):
    if not path.is_file():
        raise CloudError('La copia local no está disponible en el dispositivo.', 400)
    stem = path.stem.lower()
    if len(stem) == 64:
        with path.open('rb') as stream:
            if stem != hashlib.file_digest(stream, 'sha256').hexdigest():
                raise CloudError('La copia local no supera la comprobación de integridad.', 400)
        return stem
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def publish_project(operation,work=None,client=None,progress=lambda *_:None,first_attempt=False,out_meta=None):
    from .models import RemoteReference
    from .portable import attach_manifest
    from .sync import manifest_sync_snapshot
    from mobileApp.models import PdfPlan
    from mobileApp.project_service import open_plan_source, validate_pdf_source
    from mobileApp.xlsx_package import sheet_revisions_bytes
    work=work or context();client=client or SessionClient(work['session']);payload=operation.payload
    progress('preparing',10)
    media=Path(work['media']).resolve()
    alias=work.get('alias') if isinstance(work,dict) else None
    prior_ref=(RemoteReference.objects.using(alias).filter(pk=operation.entity).first()
               if alias else RemoteReference.objects.filter(pk=operation.entity).first())
    prior_meta=dict(prior_ref.metadata or {}) if prior_ref and isinstance(prior_ref.metadata,dict) else {}
    skip_source=bool(payload.get('base_revision'))
    base_meta_rev=str(payload.get('base_metadata_revision') or '')
    cloud_op_id=str(payload.get('cloud_operation_id') or operation.pk)
    supersedes_op_id=str(payload.get('supersedes_operation_id') or '')
    def _supersedes_field():
        return {'supersedes_operation_id':supersedes_op_id} if supersedes_op_id and supersedes_op_id!=cloud_op_id else {}
    is_manifest_v1=payload.get('snapshot_format')=='manifest_v1' and bool(payload.get('manifest_ref'))
    fast_chunk_size=4*1024*1024
    with tempfile.TemporaryDirectory(prefix='planos-transfer-') as temporary:
        root=Path(temporary)
        book_path=root/'book.xlsx'
        source_path=root/'source.pdf'
        raw_wb_sha256=''
        wb_source_path=None
        source_name=str(payload.get('source_name') or prior_meta.get('source_name') or '')
        if is_manifest_v1:
            manifest_path=(media/payload['manifest_ref']).resolve()
            if not manifest_path.is_relative_to(media):raise CloudError('La referencia del manifiesto local no es válida.',400)
            _verify_hashed_file(manifest_path)
            manifest=json.loads(manifest_path.read_text(encoding='utf-8'))
            if manifest.get('kind')!='pdf':raise CloudError('La publicación de DXF se debe validar en una etapa aparte. La copia local se conserva.',409)
            wb_ref=str(payload.get('workbook_ref') or '')
            wb_source_path=(media/wb_ref).resolve() if wb_ref else None
            if wb_source_path is None or not wb_source_path.is_relative_to(media) or not wb_source_path.is_file():
                raise CloudError('El Excel local del plano no está disponible.',400)
            raw_wb_sha256=str(payload.get('workbook_sha256') or '').lower()
            if len(raw_wb_sha256)!=64:
                raw_wb_sha256=_verify_hashed_file(wb_source_path)
            else:
                wb_stem=wb_source_path.stem.lower()
                if len(wb_stem)==64 and wb_stem!=raw_wb_sha256:
                    raise CloudError('La copia local del Excel no supera la comprobación de integridad.',400)
            src_size=int(payload.get('source_size') or 0)
            src_pages=payload.get('pages') if isinstance(payload.get('pages'),list) else []
            if (skip_source and source_name and prior_meta.get('source_name')==source_name
                    and src_size>0 and int(prior_meta.get('source_size') or 0)==src_size
                    and prior_meta.get('source_md5') and prior_meta.get('source_sha256') and src_pages):
                source_info={'size':src_size,'md5':str(prior_meta['source_md5']).lower(),'sha256':str(prior_meta['source_sha256']).lower()}
                pages=src_pages
            else:
                cache_key=(operation.entity,'manifest',source_name,src_size)
                with _SOURCE_META_LOCK:
                    cached_source=_SOURCE_META_CACHE.get(cache_key)
                    if cached_source is not None:
                        _SOURCE_META_CACHE.move_to_end(cache_key)
                if cached_source is not None and skip_source:
                    source_info=dict(cached_source['info'])
                    pages=cached_source['pages']
                else:
                    local_pdf=(media/source_name).resolve() if source_name else None
                    if local_pdf is not None and local_pdf.is_relative_to(media) and local_pdf.is_file():
                        shutil.copyfile(local_pdf,source_path)
                    else:
                        plan_qs=PdfPlan.objects.using(alias) if alias else PdfPlan.objects
                        plan_obj=plan_qs.filter(pk=payload.get('plan_id')).first()
                        if plan_obj is None:raise CloudError('El PDF original del plano no está disponible.',400)
                        with open_plan_source('pdf',plan_obj) as src_pdf,source_path.open('wb') as out_pdf:
                            shutil.copyfileobj(src_pdf,out_pdf)
                    source_info=_file_hashes(source_path)
                    pages=src_pages if src_pages else validate_pdf_source(source_path.read_bytes())
                    with _SOURCE_META_LOCK:
                        _SOURCE_META_CACHE[cache_key]={'info':dict(source_info),'pages':pages}
                        if len(_SOURCE_META_CACHE)>16:_SOURCE_META_CACHE.popitem(last=False)
            remote_wb_info=prior_meta.get('remote_workbook_info') if isinstance(prior_meta.get('remote_workbook_info'),dict) else {}
            workbook_unchanged=bool(
                skip_source
                and raw_wb_sha256
                and str(prior_meta.get('local_workbook_sha256') or '').lower()==raw_wb_sha256
                and remote_wb_info.get('md5')
                and remote_wb_info.get('sha256')
                and int(remote_wb_info.get('size') or 0)>0
            )
            if workbook_unchanged:
                wb_declared={'size':int(remote_wb_info['size']),'md5':str(remote_wb_info['md5']).lower(),'sha256':str(remote_wb_info['sha256']).lower()}
                if out_meta is not None:
                    prev_sync_base=prior_meta.get('sync_base') if isinstance(prior_meta.get('sync_base'),dict) else {}
                    out_meta['sync_base']=manifest_sync_snapshot(manifest,sheet_hashes=prev_sync_base.get('sheet_hashes') or {})
                    out_meta['local_workbook_sha256']=raw_wb_sha256
                    out_meta['remote_workbook_info']=dict(wb_declared)
                    out_meta['source_sha256']=source_info['sha256']
                    if source_name:out_meta['source_name']=source_name
                progress('database',55)
                meta_begin=client.request('/publications/begin',{'protocol':2,'operation_id':cloud_op_id,'project_key':operation.entity,
                    'base_revision':payload.get('base_revision',''),
                    **({'base_metadata_revision':base_meta_rev} if base_meta_rev else {}),
                    **_supersedes_field(),
                    'metadata_only':True,
                    'name':payload['name'],'kind':payload['kind'],
                    **({'edit_sector_id': payload['edit_sector_id']} if payload.get('edit_sector_id') else {}),
                    'manifest':manifest,'pages':pages,'files':{'source':source_info,'workbook':wb_declared}})
                if meta_begin.get('committed'):return meta_begin['receipt']
                if not meta_begin.get('require_workbook'):
                    raise CloudError('La nube no confirmó el guardado rápido de metadatos. Se reintentará.',503)
                prev_op_id=cloud_op_id
                cloud_op_id=str(uuid4())
                supersedes_op_id=prev_op_id
                operation.payload={**operation.payload,'cloud_operation_id':cloud_op_id,'supersedes_operation_id':supersedes_op_id}
                if alias:
                    operation.save(using=alias,update_fields=['payload'])
                else:
                    operation.save(update_fields=['payload'])
            shutil.copyfile(wb_source_path,book_path)
            if not skip_source and not source_path.exists():
                local_pdf=(media/source_name).resolve() if source_name else None
                if local_pdf is not None and local_pdf.is_relative_to(media) and local_pdf.is_file():
                    shutil.copyfile(local_pdf,source_path)
        else:
            archive=(media/payload['content']).resolve()
            if not archive.is_relative_to(media):raise CloudError('La referencia del archivo local no es válida.',400)
            _verify_hashed_file(archive)
            with zipfile.ZipFile(archive) as package:
                manifest=json.loads(package.read('manifest.json'))
                if manifest.get('kind')!='pdf':raise CloudError('La publicación de DXF se debe validar en una etapa aparte. La copia local se conserva.',409)
                with package.open('workbooks/w1.xlsx') as src_book,book_path.open('wb') as out_book:
                    shutil.copyfileobj(src_book,out_book)
                source_zip=package.getinfo(manifest['source'])
                cache_key=(operation.entity,source_zip.CRC,source_zip.file_size)
                with _SOURCE_META_LOCK:
                    cached_source=_SOURCE_META_CACHE.get(cache_key)
                    if cached_source is not None:
                        _SOURCE_META_CACHE.move_to_end(cache_key)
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
            raw_wb_sha256=_file_hashes(book_path)['sha256']
        if out_meta is not None:
            out_meta['sync_base']=manifest_sync_snapshot(manifest,sheet_hashes=sheet_revisions_bytes(book_path.read_bytes()))
        attach_manifest(book_path,manifest,source_path,operation.entity,source_sha256=source_info['sha256'])
        book_info=_file_hashes(book_path)
        if out_meta is not None:
            out_meta['local_workbook_sha256']=raw_wb_sha256
            out_meta['remote_workbook_info']=dict(book_info)
            out_meta['source_sha256']=source_info['sha256']
            if source_name:out_meta['source_name']=source_name
        begin=client.request('/publications/begin',{'protocol':2,'operation_id':cloud_op_id,'project_key':operation.entity,
            'base_revision':payload.get('base_revision',''),
            **({'base_metadata_revision':base_meta_rev} if base_meta_rev else {}),
            **_supersedes_field(),
            'name':payload['name'],'kind':payload['kind'],
            **({'edit_sector_id': payload['edit_sector_id']} if payload.get('edit_sector_id') else {}),
            'manifest':manifest,'pages':pages,'files':{'source':source_info,'workbook':book_info}})
        if begin.get('committed'):return begin['receipt']
        resume_upload=not first_attempt or bool(begin.get('resumed'))
        if not skip_source:
            if not source_path.exists():
                if is_manifest_v1:
                    local_pdf=(media/source_name).resolve() if source_name else None
                    if local_pdf is not None and local_pdf.is_relative_to(media) and local_pdf.is_file():
                        shutil.copyfile(local_pdf,source_path)
                    else:
                        plan_qs=PdfPlan.objects.using(alias) if alias else PdfPlan.objects
                        plan_obj=plan_qs.filter(pk=payload.get('plan_id')).first()
                        if plan_obj is None:raise CloudError('El PDF original del plano no está disponible.',400)
                        with open_plan_source('pdf',plan_obj) as src_pdf,source_path.open('wb') as out_pdf:
                            shutil.copyfileobj(src_pdf,out_pdf)
                else:
                    with zipfile.ZipFile(archive) as package,package.open(manifest['source']) as src_pdf,source_path.open('wb') as out_pdf:
                        shutil.copyfileobj(src_pdf,out_pdf)
            if first_attempt:
                from django.db import connections
                progress_lock=threading.Lock()
                cancel_event=threading.Event()
                ratios={'source':0.0,'workbook':0.0}
                last_pct=[15]
                def report(role,ratio):
                    with progress_lock:
                        ratios[role]=ratio
                        pct=max(last_pct[0],int(15+(ratios['source']*0.5+ratios['workbook']*0.5)*70))
                        last_pct[0]=pct
                        progress('pdf' if ratios['source']<1.0 else 'excel',pct)
                def upload_role(role,file_path):
                    try:
                        upload_file(begin,role,file_path,client,lambda ratio:report(role,ratio),resume=resume_upload,chunk_size=fast_chunk_size,cancel_event=cancel_event)
                    except Exception:
                        cancel_event.set()
                        raise
                    finally:
                        connections.close_all()
                with ThreadPoolExecutor(max_workers=2) as pool:
                    src_future=pool.submit(upload_role,'source',source_path)
                    wb_future=pool.submit(upload_role,'workbook',book_path)
                    first_error=None
                    for future in (src_future,wb_future):
                        try:
                            future.result()
                        except Exception as exc:
                            if first_error is None:
                                first_error=exc
                    if first_error is not None:
                        raise first_error
            else:
                # Weak/interrupted connections fall back to sequential 256 KiB chunks.
                retry_chunk=256*1024
                upload_file(begin,'source',source_path,client,lambda ratio:progress('pdf',int(15+ratio*35)),resume=resume_upload,chunk_size=retry_chunk)
                upload_file(begin,'workbook',book_path,client,lambda ratio:progress('excel',int(50+ratio*35)),resume=resume_upload,chunk_size=retry_chunk)
        else:
            upload_file(begin,'workbook',book_path,client,lambda ratio:progress('excel',int(20+ratio*65)),resume=resume_upload,chunk_size=fast_chunk_size if first_attempt else 256*1024)
        progress('database',95)
        return client.request('/publications/commit',{'operation_id':cloud_op_id})

def upload_file(begin,role,path,client,progress=lambda *_:None,*,resume=True,chunk_size=1024*1024,cancel_event=None):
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
            if cancel_event is not None and cancel_event.is_set():
                raise CloudError('Subida interrumpida para reintentar.',503)
            source.seek(offset);chunk=source.read(min(chunk_size,size-offset))
            result=client.request(route,method='PUT',binary=chunk,content_type='application/octet-stream',
                extra_headers={'Content-Range':f'bytes {offset}-{offset+len(chunk)-1}/{size}'})
            next_offset=result.get('offset')
            if not isinstance(next_offset,int) or not offset<next_offset<=size:raise CloudError('La transferencia no confirmó el avance esperado. Se reintentará.',503)
            offset=next_offset;progress(offset/size)
