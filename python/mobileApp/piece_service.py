"""Shared piece catalog: immutable local sheets and one workbook at Drive root."""
from collections import defaultdict
from dataclasses import dataclass, field
from io import BytesIO
import json
import hashlib
import logging
from pathlib import Path
import re
import threading
import time
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4
from zipfile import ZipFile

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import ButtonCategory, SavedPiece, PieceDeletion, WorkbookDocument, Motor, PdfMarker
from .motor_service import single_sheet, stamp_origin, inspect_motor
from .xlsx_package import append_sheet, rename_sheet, remove_sheet, sheet_names, unique_name
from .tenant_runtime import workspace


@dataclass
class CatalogState:
    write_lock: object = field(default_factory=threading.Lock)
    queue_lock: object = field(default_factory=threading.Lock)
    read_lock: object = field(default_factory=threading.Lock)
    queued: bool = False
    retry_after: float = 0
    read_at: float = 0
    retry_timer: object = None


_catalog_states = defaultdict(CatalogState)
logger = logging.getLogger(__name__)


def _safe_filename(name):
    return (re.sub(r'[\\/:*?"<>|\x00-\x1f]+', '-', str(name or '')).strip(' .') or 'Pieza')[:240] + '.xlsx'


def _cleanup_replaced_ref(ref):
    if not isinstance(ref, str) or not ref:
        return
    try:
        from django.core.files.storage import default_storage
        default_storage.delete(ref)
    except Exception:
        pass


def catalog_state():
    company = workspace.get()
    return _catalog_states[company.company_id if company else None]


def piece_category(value):
    try:
        return ButtonCategory.objects.get(pk=UUID(str(value)))
    except (ButtonCategory.DoesNotExist, ValueError, TypeError, AttributeError) as exc:
        raise ValidationError('Seleccione la categoría de la pieza.') from exc


def read_catalog():
    from .cloud_projects import drive_command
    with TemporaryDirectory(prefix='pieces-read-') as directory:
        result = drive_command('--read-pieces', '--output', directory)
        content = (Path(directory)/'pieces.xlsx').read_bytes() if result['library'] else None
    return result['library'], result['pieces'], content


def discard_piece(record):
    document_id = record.workbook_id
    record.delete()
    if Motor.objects.filter(source_workbook_id=document_id).exists() or PdfMarker.objects.filter(source_workbook_id=document_id).exists():
        return
    WorkbookDocument.objects.filter(pk=document_id, saved_motor__isnull=True, markers__isnull=True, motors__isnull=True,
        pdf_workspaces__isnull=True, pdf_listings__isnull=True, cad_workspaces__isnull=True, cad_listings__isnull=True).delete()


def remote_deletions():
    from .cloud_projects import supabase_query
    return {str(UUID(row['id'])) for row in supabase_query('SELECT id::text FROM public.piece_deletions;', read_only=True).get('rows', []) if row.get('id')}


def apply_deletions(identifiers):
    for identifier in identifiers:
        PieceDeletion.objects.get_or_create(pk=identifier, defaults={'synced':True})
        record = SavedPiece.objects.filter(uuid=identifier).first()
        if record:
            discard_piece(record)


def import_catalog(index, content, deleted=()):
    apply_deletions(deleted)
    deleted = set(deleted) | {str(value) for value in PieceDeletion.objects.values_list('pk', flat=True)}
    if content is None:
        return
    names = sheet_names(content)
    replaced_refs = []
    with transaction.atomic():
        pending_updates = []
        new_items = []
        for item in index:
            identifier = UUID(item['id'])
            if str(identifier) in deleted:
                continue
            if (item.get('sheet') not in names or not isinstance(item.get('name'), str) or not item['name'].strip() or len(item['name']) > 120
                    or not isinstance(item.get('category_name'), str) or not item['category_name'].strip() or len(item['category_name']) > 80):
                raise ValidationError('El catálogo contiene una pieza no válida.')
            category = ButtonCategory.objects.filter(pk=UUID(item['category_id'])).first() or ButtonCategory.objects.filter(name__iexact=item['category_name']).first()
            if category is None:
                category = ButtonCategory.objects.create(pk=UUID(item['category_id']), name=item['category_name'])
            existing = SavedPiece.objects.select_related('workbook').filter(uuid=identifier).first()
            version = item.get('version', '')
            if existing and (existing.cloud_status != 'synced' or existing.cloud_version == version):
                continue
            selected = stamp_origin(single_sheet(content, item['sheet']), identifier)
            fingerprint, _ = inspect_motor(selected)
            digest = hashlib.sha256((str(identifier) + fingerprint).encode()).hexdigest()
            final_key = f'{category.pk}:{item["name"].casefold()}'
            if existing:
                pending_updates.append((existing, item, category, selected, digest, version, final_key))
            else:
                new_items.append((identifier, item, category, selected, digest, version, final_key))
        # Two-phase rename prevents UNIQUE(name_key) collisions when swapping/reusing piece names.
        for existing, _, _, _, _, _, final_key in pending_updates:
            if existing.name_key != final_key:
                SavedPiece.objects.filter(pk=existing.pk).update(name_key=f'__tmp__{existing.pk}_{uuid4().hex}')
        for existing, item, category, selected, digest, version, final_key in pending_updates:
            previous_ref = existing.workbook.__dict__.get('content')
            WorkbookDocument.objects.filter(pk=existing.workbook_id).update(
                content=selected, revision=existing.workbook.revision + 1,
                name=_safe_filename(item['name']), updated_at=timezone.now(),
            )
            if isinstance(previous_ref, str) and previous_ref:
                replaced_refs.append(previous_ref)
            SavedPiece.objects.filter(pk=existing.pk).update(
                name=item['name'], name_key=final_key,
                category=category, cloud_sheet=item['sheet'], cloud_version=version, data_fingerprint='',
                fingerprint=digest,
            )
        for identifier, item, category, selected, digest, version, final_key in new_items:
            if SavedPiece.objects.filter(name_key=final_key).exists():
                continue
            document = WorkbookDocument.objects.create(
                name=_safe_filename(item['name']), content=selected, is_motor=True, origin_uuid=identifier,
            )
            SavedPiece.objects.create(
                uuid=identifier, name=item['name'], name_key=final_key,
                fingerprint=digest, data_fingerprint='', workbook=document, category=category,
                cloud_sheet=item['sheet'], cloud_status='synced', cloud_version=version,
            )
    for ref in replaced_refs:
        _cleanup_replaced_ref(ref)


def refresh_catalog(*, force=False):
    state = catalog_state()
    with state.read_lock:
        if not force and time.monotonic() - state.read_at < 15:
            return
        _, index, content = read_catalog()
        import_catalog(index, content, remote_deletions())
        state.read_at = time.monotonic()


def sync_catalog():
    """A database lease serializes catalog merges across computers, including first creation."""
    from .cloud_projects import CloudUnavailable, drive_command, supabase_query
    lock = catalog_state().write_lock
    if not lock.acquire(blocking=False):
        return 'busy'
    lease = str(uuid4())
    acquired = False
    try:
        rows = supabase_query(f"""INSERT INTO public.piece_library_registry(singleton) VALUES(true) ON CONFLICT DO NOTHING;
            UPDATE public.piece_library_registry SET lease='{lease}', lease_until=now()+interval '5 minutes'
            WHERE singleton AND (lease_until IS NULL OR lease_until < now()) RETURNING singleton;""", read_only=False).get('rows', [])
        acquired = bool(rows)
        if not acquired:
            raise CloudUnavailable('Otra instalación está actualizando piezas.xlsx. Reintente en unos segundos.')
        library, index, content = read_catalog()
        deleted = remote_deletions() | {str(value) for value in PieceDeletion.objects.values_list('pk', flat=True)}
        apply_deletions(deleted)
        if deleted:
            ids = ','.join("'"+str(UUID(value))+"'" for value in deleted)
            # Record deletion intent first, so an offline cache cannot resurrect a piece.
            supabase_query(f"BEGIN; INSERT INTO public.piece_deletions(id) SELECT id::uuid FROM unnest(ARRAY[{ids}]) AS d(id) ON CONFLICT DO NOTHING; DELETE FROM public.saved_pieces WHERE id IN ({ids}); COMMIT;", read_only=False)
        for item in list(index):
            if item['id'] not in deleted:
                continue
            if len(sheet_names(content)) == 1:
                from .plan_workbook import empty_workbook
                content = rename_sheet(empty_workbook(), 'Sin fichas', 'Sin piezas')[0]
            else:
                content = remove_sheet(content, item['sheet'])
            index.remove(item)
        known = {row['id'] for row in index}
        records = list(SavedPiece.objects.select_related('category', 'workbook').order_by('created_at', 'id'))
        revisions = {str(record.uuid):record.workbook.revision for record in records}
        dirty_ids = {str(record.uuid) for record in records if record.cloud_status != 'synced'}
        for record in records:
            if str(record.uuid) in known:
                item = next(item for item in index if item['id']==str(record.uuid))
                if record.cloud_status != 'local':
                    continue
                if record.cloud_version and item.get('version') and item['version'] != record.cloud_version:
                    logger.warning('Skipping piece %s upload because remote version %s differs from base %s.',
                                   record.uuid, item.get('version'), record.cloud_version)
                    continue
                if len(sheet_names(content)) == 1:
                    content = None
                else:
                    content = remove_sheet(content, item['sheet'])
                index.remove(item)
            category = record.category
            if category is None:
                category = ButtonCategory.objects.filter(name__iexact='Motores').first() or ButtonCategory.objects.order_by('name').first()
            if category is None:
                logger.warning('Skipping piece %s sync because no categories exist.', record.uuid)
                continue
            source = bytes(record.workbook.content)
            source_name = sheet_names(source)[0]
            requested = f'{category.name}-{record.name}'
            if content is None or (not index and sheet_names(content) == ['Sin piezas']):
                title = unique_name([], requested)
                content = rename_sheet(single_sheet(source, source_name), source_name, title)[0]
            else:
                content, title = append_sheet(content, source, source_name, requested)
            index.append({'id':str(record.uuid), 'name':record.name, 'category_id':str(category.pk), 'category_name':category.name, 'sheet':title, 'version':uuid4().hex})
            known.add(str(record.uuid))
        if content is None:
            PieceDeletion.objects.filter(pk__in=deleted).update(synced=True)
            return 'ok'
        with TemporaryDirectory(prefix='pieces-write-') as directory:
            base = Path(directory)
            (base/'catalog.xlsx').write_bytes(content)
            (base/'index.json').write_text(json.dumps(index), encoding='utf-8')
            args = ['--write-pieces', '--file', str(base/'catalog.xlsx'), '--index', str(base/'index.json')]
            if library:
                args += ['--drive-id', library['id'], '--modified-time', library['modifiedTime']]
            published = drive_command(*args)['library']
        sql = ''
        for item in index:
            def literal(value):
                return "'"+str(value).replace("'", "''")+"'"
            sql += f"""INSERT INTO public.button_categories(id,name) VALUES({literal(item['category_id'])},{literal(item['category_name'])}) ON CONFLICT DO NOTHING;
                INSERT INTO public.saved_pieces(id,name,category_id,category_name,drive_file_id,sheet_name)
                VALUES({literal(item['id'])},{literal(item['name'])},(SELECT id FROM public.button_categories WHERE id={literal(item['category_id'])}::uuid OR lower(name)=lower({literal(item['category_name'])}) LIMIT 1),{literal(item['category_name'])},{literal(published['id'])},{literal(item['sheet'])})
                ON CONFLICT(id) DO UPDATE SET name=excluded.name,category_id=excluded.category_id,category_name=excluded.category_name,
                drive_file_id=excluded.drive_file_id,sheet_name=excluded.sheet_name,updated_at=now();"""
            if item['id'] in dirty_ids:
                SavedPiece.objects.filter(uuid=item['id'], workbook__revision=revisions[item['id']]).update(cloud_sheet=item['sheet'], cloud_status='uploaded', cloud_version=item.get('version', ''))
        ids = ','.join("'"+str(UUID(item['id']))+"'" for item in index)
        sql += f"DELETE FROM public.saved_pieces WHERE drive_file_id='{published['id']}'" + (f' AND id NOT IN ({ids})' if ids else '') + ';'
        supabase_query('BEGIN; '+sql+f" UPDATE public.piece_library_registry SET drive_file_id='{published['id']}' WHERE singleton; COMMIT;", read_only=False)
        for item in index:
            SavedPiece.objects.filter(uuid=item['id'], cloud_status='uploaded', cloud_version=item.get('version', '')).update(cloud_status='synced')
        PieceDeletion.objects.filter(pk__in=deleted).update(synced=True)
        import_catalog(index, content, deleted)
        return 'ok'
    finally:
        try:
            if acquired:
                supabase_query(f"UPDATE public.piece_library_registry SET lease=NULL,lease_until=NULL WHERE lease='{lease}';", read_only=False)
        finally:
            lock.release()


def _schedule_catalog_retry(state, delay):
    from .tenant_runtime import capture_workspace
    with state.queue_lock:
        if state.retry_timer is not None:
            return
        def fire():
            with state.queue_lock:
                state.retry_timer = None
            queue_catalog_sync()
        timer = threading.Timer(delay, capture_workspace(fire))
        timer.daemon = True
        state.retry_timer = timer
        timer.start()


def queue_catalog_sync():
    from .terminal_monitor import enqueue_sync_task, is_monitor_enabled
    if not is_monitor_enabled():
        return
    state = catalog_state()
    def enqueue():
        with state.queue_lock:
            if state.queued:
                return
            remaining = state.retry_after - time.monotonic()
            if remaining > 0:
                _schedule_catalog_retry(state, remaining)
                return
            state.queued = True
        def task():
            outcome = 'ok'
            try:
                outcome = sync_catalog() or 'ok'
                if outcome == 'ok':
                    state.read_at = 0
            except Exception:
                state.retry_after = time.monotonic() + 45
                _schedule_catalog_retry(state, 45.0)
                raise
            finally:
                with state.queue_lock:
                    state.queued = False
            if outcome == 'busy':
                _schedule_catalog_retry(state, 1.5)
                return
            if SavedPiece.objects.exclude(cloud_status='synced').exists() or PieceDeletion.objects.filter(synced=False).exists():
                queue_catalog_sync()
        enqueue_sync_task(task)
    transaction.on_commit(enqueue)
