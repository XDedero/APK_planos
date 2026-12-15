"""Portable legacy reader and the device publication protocol."""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json,logging,tempfile,zipfile
from pathlib import Path
from uuid import UUID
from zipfile import BadZipFile
from .cloud import request,CloudError
from .publication import synchronize,publish_project,upload_file

def _normalize_remote_markers(raw_markers, valid_sheets, listing_names, embedded_markers=None, *, source='tenant'):
    unmatched = list(embedded_markers or []) if source != 'tenant' else []

    def take_embedded(marker):
        mkey = marker.get('maintenance_key')
        if mkey:
            for idx, row in enumerate(unmatched):
                if row.get('maintenance_key') == mkey:
                    return unmatched.pop(idx)
        target = (marker.get('page'), marker.get('sheet') or '', marker.get('label') or '')
        for idx, row in enumerate(unmatched):
            if (row.get('page'), row.get('sheet') or '', row.get('label') or '') == target:
                return unmatched.pop(idx)
        for idx, row in enumerate(unmatched):
            if row.get('page') == marker.get('page') and row.get('x') == marker.get('x') and row.get('y') == marker.get('y'):
                return unmatched.pop(idx)
        return None

    import re
    hex_color = re.compile(r'^#[0-9a-fA-F]{6}$')
    normalized = []
    for raw in raw_markers:
        if not isinstance(raw, dict):
            continue
        fallback = take_embedded(raw)
        entry = {**(fallback or {}), **{k: v for k, v in raw.items() if v is not None}}
        raw_sheet = raw.get('sheet') or ''
        sheet = raw_sheet if raw_sheet and raw_sheet in valid_sheets and raw_sheet not in listing_names else ''
        entry['sheet'] = sheet
        entry['workbook'] = 'w1' if sheet else None
        color = str(entry.get('button_color') or '').strip()
        entry['button_color'] = color if hex_color.match(color) else ''
        if raw.get('sector_id') is None:
            entry.pop('sector_id', None)
        if raw.get('category_id') is None:
            entry.pop('category_id', None)
            entry.pop('category_name', None)
        normalized.append(entry)
    return normalized


def _overlay_remote_metadata(manifest, metadata, book_bytes):
    from mobileApp.xlsx_package import sheet_names

    if not isinstance(metadata, dict) or not isinstance(metadata.get('markers'), list):
        return manifest
    updated = dict(manifest)
    valid_sheets = set(sheet_names(book_bytes))
    raw_sheets = metadata.get('sheets')
    if (isinstance(raw_sheets, list) and raw_sheets
            and all(isinstance(row, dict) and isinstance(row.get('name'), str) for row in raw_sheets)):
        sheet_names_from_meta = {row['name'] for row in raw_sheets}
        if len(raw_sheets) == len(sheet_names_from_meta) and sheet_names_from_meta == valid_sheets:
            updated['sheets'] = [
                {
                    'name': row['name'],
                    'is_listing': bool(row.get('is_listing')),
                    'is_primary': bool(row.get('is_primary')),
                    'is_protected': bool(row.get('is_protected', row.get('is_primary'))),
                    'listing_order': int(row.get('listing_order') or 0),
                    'origin_uuid': row.get('origin_uuid') or None,
                }
                for row in raw_sheets
            ]
    listing_names = {row['name'] for row in (updated.get('sheets') or []) if isinstance(row, dict) and row.get('is_listing')}
    updated['markers'] = _normalize_remote_markers(
        metadata['markers'], valid_sheets, listing_names,
        embedded_markers=manifest.get('markers'),
        source=metadata.get('source') or 'mirror',
    )
    if isinstance(metadata.get('name'), str) and metadata['name'].strip():
        updated['name'] = metadata['name']
    if isinstance(metadata.get('display_settings'), dict):
        updated['display_settings'] = metadata['display_settings']
    if isinstance(metadata.get('sectors'), list):
        updated['sectors'] = metadata['sectors']
    if isinstance(metadata.get('auto_save'), bool):
        updated['auto_save'] = metadata['auto_save']
    return updated


def _legacy_manifest_from_metadata(item, metadata, book_bytes):
    from mobileApp.xlsx_package import sheet_names

    sheets = sheet_names(book_bytes)
    workbook_name = (item.get('workbookMetadata') or {}).get('name')
    if not isinstance(workbook_name, str) or not workbook_name.lower().endswith('.xlsx') or len(workbook_name) > 255:
        workbook_name = Path(item['name']).stem[:250] + '.xlsx'
    markers = metadata['markers']
    used = {marker.get('sheet') for marker in markers}
    listings = [name for name in sheets if name not in used and name.casefold().startswith('listado')]
    valid_sheets = set(sheets)
    listing_set = set(listings)
    markers = _normalize_remote_markers(markers, valid_sheets, listing_set, source=metadata.get('source') or 'mirror')
    manifest = {
        'format': 'motor-plan-project', 'version': 3, 'kind': 'pdf',
        'name': metadata.get('name') or item['name'],
        'source': 'plan/source.pdf', 'markers': markers,
        'display_settings': metadata.get('display_settings', {}),
        'sectors': metadata.get('sectors', []),
        'owner_username': item.get('owner_username', ''),
        'workbook': 'w1', 'workbook_mode': metadata.get('plan_mode') or 'imported',
        'listing': 'w1', 'listing_name': workbook_name, 'sheets': [],
        'workbooks': [{'key': 'w1', 'name': workbook_name, 'path': 'workbooks/w1.xlsx', 'origin_uuid': None}],
    }
    if isinstance(metadata.get('auto_save'), bool):
        manifest['auto_save'] = metadata['auto_save']
    manifest['sheets'] = [{
        'name': name, 'is_listing': name in listings,
        'is_primary': bool(listings and name == listings[0]),
        'is_protected': bool(listings and name == listings[0]),
        'listing_order': listings.index(name) + 1 if name in listings else 0,
    } for name in sheets]
    saved_sheets = metadata.get('sheets')
    if isinstance(saved_sheets, list):
        by_name = {row.get('name'): row for row in saved_sheets
                   if isinstance(row, dict) and isinstance(row.get('name'), str)}
        for row in manifest['sheets']:
            saved = by_name.get(row['name'], {})
            for field in ('is_listing', 'is_primary', 'is_protected'):
                if isinstance(saved.get(field), bool):
                    row[field] = saved[field]
            if row['is_primary'] and 'is_listing' not in saved:
                row['is_listing'] = True
            if type(saved.get('listing_order')) is int:
                row['listing_order'] = saved['listing_order']
            if saved.get('origin_uuid'):
                row['origin_uuid'] = saved['origin_uuid']
        listings = [row['name'] for row in manifest['sheets'] if row['is_listing']]
    if not listings:
        manifest['listing'] = None
    listing_set = set(listings)
    manifest['markers'] = _normalize_remote_markers(
        metadata['markers'], valid_sheets, listing_set, source=metadata.get('source') or 'mirror',
    )
    return manifest


def _stream_md5_and_size(stream):
    md5 = hashlib.md5()
    size = 0
    while chunk := stream.read(256 * 1024):
        md5.update(chunk)
        size += len(chunk)
    return md5.hexdigest(), size


def _local_source_match(previous, ref_meta, remote_md5, remote_size, temporary):
    """Check whether previous.source matches remote MD5/size without downloading from Drive."""
    if not previous or not previous.source or not getattr(previous, 'pages', None) or not remote_md5:
        return None
    if remote_size and previous.size != remote_size:
        return None
    cached_name = (ref_meta or {}).get('source_name') or ''
    cached_md5 = str((ref_meta or {}).get('source_md5') or '').lower()
    cached_size = int((ref_meta or {}).get('source_size') or 0)
    try:
        storage_path = Path(previous.source.path)
        if not storage_path.is_file():
            return None
    except (NotImplementedError, AttributeError, ValueError, OSError):
        storage_path = None
    if cached_md5 and cached_name == previous.source.name and cached_md5 == remote_md5 and (not cached_size or not remote_size or cached_size == remote_size):
        if storage_path is not None and storage_path.stat().st_size == previous.size:
            return storage_path
    try:
        with previous.source.open('rb') as stream:
            actual_md5, actual_size = _stream_md5_and_size(stream)
    except OSError:
        return None
    if actual_md5 != remote_md5 or (remote_size and actual_size != remote_size):
        return None
    if storage_path is not None:
        return storage_path
    copied = Path(temporary) / 'local_source.pdf'
    with previous.source.open('rb') as src, copied.open('wb') as dst:
        while chunk := src.read(256 * 1024):
            dst.write(chunk)
    return copied


def _local_workbook_matches(workbook, ref_meta):
    if workbook is None or not ref_meta:
        return False
    if ref_meta.get('workbook_id') == workbook.pk and ref_meta.get('workbook_revision') == workbook.revision:
        return True
    expected_sha = str(ref_meta.get('workbook_sha256') or '').lower()
    if expected_sha:
        try:
            ref = workbook.__dict__.get('content')
            if isinstance(ref, str) and Path(ref).stem.lower() == expected_sha:
                return True
            return hashlib.sha256(bytes(workbook.content)).hexdigest().lower() == expected_sha
        except OSError:
            return False
    return False


def _client_sheet_hashes(workbook, ref_meta):
    from mobileApp.xlsx_package import sheet_revisions_for_document
    edge_hashes = (ref_meta or {}).get('edge_sheet_hashes')
    local_hashes = (ref_meta or {}).get('local_sheet_hashes')
    if not isinstance(edge_hashes, dict) or not edge_hashes:
        return {}
    if not isinstance(local_hashes, dict) or not local_hashes:
        return dict(edge_hashes) if _local_workbook_matches(workbook, ref_meta) else {}
    current_local = sheet_revisions_for_document(workbook)
    return {
        name: edge_hashes[name]
        for name, py_hash in current_local.items()
        if local_hashes.get(name) == py_hash and name in edge_hashes
    }


def download_project_files(item, temporary, *, client=None, local_source_path=None, local_book_bytes=None):
    remote = client or request
    source = Path(local_source_path) if local_source_path else Path(temporary) / 'source.pdf'
    book = Path(temporary) / 'book.xlsx'
    metadata_rev = item.get('metadata_revision') or ''
    use_local_book = local_book_bytes is not None
    fetch_metadata = (bool(metadata_rev) or use_local_book) and not item.get('archive')
    need_pdf = local_source_path is None
    need_book = not use_local_book
    metadata_future = None
    pdf_future = None
    book_future = None
    workers = int(need_pdf) + int(need_book) + int(fetch_metadata)
    if workers:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            if need_pdf:
                pdf_future = pool.submit(remote, '/files/' + item['source'], output=source)
            if need_book:
                book_future = pool.submit(remote, '/files/' + item['workbook'], output=book)
            if fetch_metadata:
                metadata_future = pool.submit(remote, '/projects/' + item['id'] + '/metadata')
            if pdf_future is not None:
                pdf_future.result()
            if book_future is not None:
                book_future.result()
    remote_metadata = metadata_future.result() if metadata_future is not None else None
    manifest = item.get('manifest')
    if use_local_book and remote_metadata is not None:
        from mobileApp.xlsx_package import sheet_names
        local_sheets = set(sheet_names(local_book_bytes))
        meta_sheets = [row.get('name') for row in (remote_metadata.get('sheets') or []) if isinstance(row, dict) and row.get('name')]
        if not meta_sheets or set(meta_sheets) != local_sheets:
            remote('/files/' + item['workbook'], output=book)
            use_local_book = False
            local_book_bytes = None
    book_bytes = local_book_bytes if use_local_book else book.read_bytes()
    if use_local_book:
        manifest = _overlay_remote_metadata(manifest, remote_metadata, book_bytes) if manifest else _legacy_manifest_from_metadata(item, remote_metadata, book_bytes)
        return manifest, None if not need_pdf else source.read_bytes(), None
    if not manifest:
        from .portable import read_manifest
        manifest = read_manifest(book, source=source, project_key=item['projectKey'])
    source_bytes = None if not need_pdf else source.read_bytes()
    if manifest:
        if remote_metadata is not None:
            manifest = _overlay_remote_metadata(manifest, remote_metadata, book_bytes)
        return manifest, source_bytes, book_bytes
    # Older published pairs can use their saved metadata from Supabase.
    # Never silently replace existing buttons or sectors with empty lists.
    metadata = remote_metadata if remote_metadata is not None else remote('/projects/' + item['id'] + '/metadata')
    manifest = _legacy_manifest_from_metadata(item, metadata, book_bytes)
    return manifest, source_bytes, book_bytes


def fetch_project_update(item, temporary, *, previous=None, reference=None, client=None):
    """Fetch only changed project layers: skip unchanged PDF, unchanged XLSX, or download only changed sheets."""
    from django.core.exceptions import ValidationError
    from django.core.files.uploadedfile import SimpleUploadedFile
    from mobileApp.project_service import MAX_PROJECT_BYTES
    from mobileApp.views import validate_excel
    from mobileApp.xlsx_package import merge_sheet_delta, sheet_names

    remote = client or request
    ref_meta = (reference.metadata or {}) if reference else {}
    source_meta = item.get('sourceMetadata') or {}
    wb_meta = item.get('workbookMetadata') or {}
    remote_source_md5 = str(item.get('source_md5') or source_meta.get('md5Checksum') or '').lower()
    remote_source_size = int(item.get('source_size') or source_meta.get('size') or 0)
    remote_wb_md5 = str(item.get('workbook_md5') or wb_meta.get('md5Checksum') or '').lower()

    local_source_path = _local_source_match(previous, ref_meta, remote_source_md5, remote_source_size, temporary)
    local_book_bytes = None
    if (previous is not None and previous.workbook_id and remote_wb_md5
            and str(ref_meta.get('workbook_md5') or '').lower() == remote_wb_md5
            and _local_workbook_matches(previous.workbook, ref_meta)):
        try:
            local_book_bytes = bytes(previous.workbook.content)
        except OSError:
            local_book_bytes = None

    edge_sheet_hashes = None
    used_delta = False

    if (local_book_bytes is None and previous is not None and previous.workbook_id
            and not item.get('archive') and (item.get('supports_sheet_delta') or item.get('sheet_delta_url'))):
        try:
            current_book_bytes = bytes(previous.workbook.content)
            client_hashes = _client_sheet_hashes(previous.workbook, ref_meta)
            delta_url = item.get('sheet_delta_url') or ('/projects/' + item['id'] + '/sheets-delta')
            delta_resp = remote(delta_url, {
                'base_workbook_md5': str(ref_meta.get('workbook_md5') or ''),
                'sheet_hashes': client_hashes,
            }, method='POST')
            mode = delta_resp.get('mode')
            remote_meta = delta_resp.get('metadata')
            if isinstance(delta_resp.get('sheet_hashes'), dict) and (not remote_wb_md5 or delta_resp.get('workbook_md5', remote_wb_md5) == remote_wb_md5):
                edge_sheet_hashes = delta_resp['sheet_hashes']
            if isinstance(remote_meta, dict) and mode in ('metadata', 'delta') and not delta_resp.get('full_required'):
                sheet_order = list(delta_resp.get('sheet_order') or [])
                if mode == 'metadata':
                    if sheet_order and sheet_names(current_book_bytes) == sheet_order:
                        manifest = _legacy_manifest_from_metadata(item, remote_meta, current_book_bytes)
                        edge_sheet_hashes = delta_resp.get('sheet_hashes') if isinstance(delta_resp.get('sheet_hashes'), dict) else None
                        source_bytes = None
                        if local_source_path is None:
                            src_path = Path(temporary) / 'source.pdf'
                            remote('/files/' + item['source'], output=src_path)
                            source_bytes = src_path.read_bytes()
                        return {
                            'manifest': manifest, 'source_bytes': source_bytes, 'book_bytes': None,
                            'edge_sheet_hashes': edge_sheet_hashes,
                            'source_md5': remote_source_md5, 'source_size': remote_source_size,
                            'workbook_md5': remote_wb_md5, 'used_delta': False,
                        }
                elif mode == 'delta':
                    b64 = delta_resp.get('delta_xlsx_base64') or ''
                    delta_bytes = base64.b64decode(b64) if b64 else b''
                    origins = {}
                    for row in (remote_meta.get('sheets') or []):
                        if isinstance(row, dict) and row.get('name') and row.get('origin_uuid'):
                            try:
                                origins[row['name']] = UUID(str(row['origin_uuid']))
                            except (ValueError, TypeError, AttributeError):
                                pass
                    merged = merge_sheet_delta(
                        current_book_bytes, delta_bytes,
                        deleted_sheets=delta_resp.get('deleted_sheets') or (),
                        sheet_order=sheet_order,
                        sheet_origins=origins,
                    )
                    wb_name = str(wb_meta.get('name') or (previous.workbook.name if previous.workbook_id else 'workbook.xlsx'))
                    validate_excel(SimpleUploadedFile(wb_name, merged), max_bytes=MAX_PROJECT_BYTES, fast=True)
                    if not sheet_order or sheet_names(merged) == sheet_order:
                        manifest = _legacy_manifest_from_metadata(item, remote_meta, merged)
                        edge_sheet_hashes = delta_resp.get('sheet_hashes') if isinstance(delta_resp.get('sheet_hashes'), dict) else None
                        used_delta = True
                        source_bytes = None
                        if local_source_path is None:
                            src_path = Path(temporary) / 'source.pdf'
                            remote('/files/' + item['source'], output=src_path)
                            source_bytes = src_path.read_bytes()
                        return {
                            'manifest': manifest, 'source_bytes': source_bytes, 'book_bytes': merged,
                            'edge_sheet_hashes': edge_sheet_hashes,
                            'source_md5': remote_source_md5, 'source_size': remote_source_size,
                            'workbook_md5': remote_wb_md5, 'used_delta': True,
                        }
        except (CloudError, ValidationError, BadZipFile, KeyError, ValueError, TypeError, OSError) as exc:
            logging.getLogger(__name__).debug('Sheet delta fallback to full workbook for %s: %s', item.get('id'), exc)

    manifest, source_bytes, book_bytes = download_project_files(
        item, temporary, client=client,
        local_source_path=local_source_path, local_book_bytes=local_book_bytes,
    )
    if not edge_sheet_hashes and isinstance(item.get('sheet_hashes'), dict):
        edge_sheet_hashes = item['sheet_hashes']
    return {
        'manifest': manifest,
        'source_bytes': source_bytes,
        'book_bytes': book_bytes,
        'edge_sheet_hashes': edge_sheet_hashes,
        'source_md5': remote_source_md5,
        'source_size': remote_source_size,
        'workbook_md5': remote_wb_md5,
        'used_delta': used_delta,
    }


def reference_metadata_for(item, *, previous_meta=None, plan=None, source_md5='', source_size=0,
                           workbook_md5='', edge_sheet_hashes=None, live_info=None):
    from mobileApp.xlsx_package import sheet_revisions_for_document

    prev = dict(previous_meta or {})
    metadata = {**prev, **item}
    source_meta = item.get('sourceMetadata') or {}
    wb_meta = item.get('workbookMetadata') or {}
    resolved_src_md5 = str(source_md5 or item.get('source_md5') or source_meta.get('md5Checksum') or prev.get('source_md5') or '').lower()
    resolved_src_size = int(source_size or item.get('source_size') or source_meta.get('size') or prev.get('source_size') or (plan.size if plan else 0) or 0)
    resolved_wb_md5 = str(workbook_md5 or item.get('workbook_md5') or wb_meta.get('md5Checksum') or prev.get('workbook_md5') or '').lower()
    if resolved_src_md5:
        metadata['source_md5'] = resolved_src_md5
    if resolved_src_size:
        metadata['source_size'] = resolved_src_size
    if resolved_wb_md5:
        metadata['workbook_md5'] = resolved_wb_md5
    if plan is not None:
        if plan.source:
            metadata['source_name'] = plan.source.name
        if plan.workbook_id:
            metadata['workbook_id'] = plan.workbook_id
            metadata['workbook_revision'] = plan.workbook.revision
            ref = plan.workbook.__dict__.get('content')
            if isinstance(ref, str) and len(Path(ref).stem) == 64:
                metadata['workbook_sha256'] = Path(ref).stem.lower()
            if isinstance(edge_sheet_hashes, dict) and edge_sheet_hashes:
                metadata['edge_sheet_hashes'] = edge_sheet_hashes
                metadata['local_sheet_hashes'] = sheet_revisions_for_document(plan.workbook)
    if live_info:
        metadata['live_revision'] = live_info.get('revision', '')
        metadata['content_revision'] = live_info.get('content_revision', '')
    return metadata

def legacy_project_archive(item,destination,temporary):
    manifest, source_bytes, book_bytes = download_project_files(item, temporary)
    with zipfile.ZipFile(destination,'w',compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr('manifest.json',json.dumps(manifest,ensure_ascii=False))
        z.writestr('plan/source.pdf', source_bytes); z.writestr('workbooks/w1.xlsx', book_bytes)

def publish_catalog(operation):
    # Catalog publication uses the same versioned operation protocol as projects.
    from .portable import export_catalog
    from mobileApp.models import SavedPiece
    index,content=export_catalog()
    result=request('/catalog/begin',{'operation_id':str(operation.id),'index':index,
                    'size':len(content),'md5':hashlib.md5(content).hexdigest()})
    if result.get('committed'):
        return
    with tempfile.TemporaryDirectory() as temporary:
        path=Path(temporary)/'piezas.xlsx';path.write_bytes(content)
        upload_file(result,'catalog',path)
    request('/catalog/commit',{'operation_id':str(operation.id)})
    SavedPiece.objects.all().update(cloud_status='synced')
