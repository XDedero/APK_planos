"""Portable legacy reader and the device publication protocol."""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json,logging,tempfile,zipfile
from pathlib import Path
from uuid import UUID, uuid4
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


def download_project_files(item, temporary, *, client=None, local_source_path=None, local_book_bytes=None, need_source_bytes=False):
    remote = client or request
    source = Path(local_source_path) if local_source_path else Path(temporary) / 'source.pdf'
    book = Path(temporary) / 'book.xlsx'
    metadata_rev = item.get('metadata_revision') or ''
    use_local_book = local_book_bytes is not None
    fetch_metadata = (bool(metadata_rev) or use_local_book) and not item.get('archive')
    need_pdf = local_source_path is None
    return_pdf_bytes = need_pdf or need_source_bytes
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
                try:
                    from . import engine as _engine, pdf_cache as _pdf_cache
                    _company_id = ((_engine.principal or {}).get('user') or {}).get('company_id')
                    if _company_id and item.get('source'):
                        _src_meta = item.get('sourceMetadata') or {}
                        _pdf_cache.put_cached_pdf(
                            _company_id, item['source'], source,
                            md5=str(item.get('source_md5') or _src_meta.get('md5Checksum') or '').lower(),
                            size=int(item.get('source_size') or _src_meta.get('size') or 0),
                        )
                except Exception:
                    pass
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
        return manifest, source.read_bytes() if return_pdf_bytes else None, None
    if not manifest:
        from .portable import read_manifest
        manifest = read_manifest(book, source=source, project_key=item['projectKey'])
    source_bytes = source.read_bytes() if return_pdf_bytes else None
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
    company_id = None
    try:
        from . import engine as _engine, pdf_cache as _pdf_cache
        company_id = ((_engine.principal or {}).get('user') or {}).get('company_id')
        if local_source_path is None and company_id and item.get('source'):
            cached_pdf = _pdf_cache.get_cached_pdf(
                company_id, item['source'],
                expected_md5=remote_source_md5,
                expected_size=remote_source_size,
            )
            if cached_pdf is not None:
                local_source_path = cached_pdf
    except Exception:
        company_id = None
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
                            if company_id:
                                try:
                                    from . import pdf_cache as _pdf_cache
                                    _pdf_cache.put_cached_pdf(company_id, item['source'], source_bytes, md5=remote_source_md5, size=remote_source_size)
                                except Exception:
                                    pass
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
                            if company_id:
                                try:
                                    from . import pdf_cache as _pdf_cache
                                    _pdf_cache.put_cached_pdf(company_id, item['source'], source_bytes, md5=remote_source_md5, size=remote_source_size)
                                except Exception:
                                    pass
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
        need_source_bytes=previous is None,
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


def _canonical_json(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'))


def _round_float(value):
    if value is None:
        return None
    try:
        return round(float(value), 6)
    except (TypeError, ValueError):
        return value


def marker_identity(marker):
    mkey = marker.get('maintenance_key')
    if mkey:
        return f'mk:{str(mkey).strip().lower()}'
    sheet = str(marker.get('sheet') or '').strip()
    if sheet:
        return f"sh:{int(marker.get('page') or 0)}:{sheet}"
    return (
        f"pos:{int(marker.get('page') or 0)}:"
        f"{_round_float(marker.get('x') or 0)}:"
        f"{_round_float(marker.get('y') or 0)}:"
        f"{str(marker.get('label') or '').strip()}"
    )


def marker_digest(marker):
    normalized = {}
    for key, value in marker.items():
        if key == 'workbook':
            continue
        if key in ('x', 'y', 'area_radius_x', 'area_radius_y', 'button_scale'):
            normalized[key] = _round_float(value)
        else:
            normalized[key] = value
    normalized.setdefault('label', '')
    normalized.setdefault('sheet', '')
    normalized.setdefault('has_area', False)
    return hashlib.sha256(_canonical_json(normalized).encode('utf-8')).hexdigest()


def _marker_field_hashes(marker):
    fields = {}
    for key, value in marker.items():
        if key == 'workbook':
            continue
        norm = _round_float(value) if key in ('x', 'y', 'area_radius_x', 'area_radius_y', 'button_scale') else value
        fields[key] = _hash_json(norm)
    return fields


def _index_markers(markers):
    indexed = {}
    counts = {}
    for raw in markers or []:
        if not isinstance(raw, dict):
            continue
        base_uid = marker_identity(raw)
        n = counts.get(base_uid, 0) + 1
        counts[base_uid] = n
        uid = base_uid if n == 1 else f'{base_uid}#{n}'
        indexed[uid] = raw
    return indexed, False


def _hash_json(value):
    return hashlib.md5(_canonical_json(value).encode('utf-8')).hexdigest()


def manifest_sync_snapshot(manifest, *, sheet_hashes=None):
    sectors = (manifest or {}).get('sectors') or []
    display = (manifest or {}).get('display_settings') or {}
    indexed, duplicates = _index_markers((manifest or {}).get('markers') or [])
    sectors_by_id = (
        {str(s['id']): _hash_json(s) for s in sectors}
        if isinstance(sectors, list) and all(isinstance(s, dict) and isinstance(s.get('id'), str) and s.get('id') for s in sectors)
        else None
    )
    display_by_key = {str(k): _hash_json(v) for k, v in display.items()} if isinstance(display, dict) else {}
    return {
        'markers': {uid: marker_digest(m) for uid, m in indexed.items()},
        'marker_fields': {uid: _marker_field_hashes(m) for uid, m in indexed.items()},
        'duplicate_ids': duplicates,
        'sectors_hash': _hash_json(sectors),
        'sectors_by_id': sectors_by_id,
        'display_hash': _hash_json(display),
        'display_by_key': display_by_key,
        'name': str((manifest or {}).get('name') or ''),
        'sheet_hashes': dict(sheet_hashes or {}),
    }


def plan_sync_snapshot(plan):
    from mobileApp.button_descriptions import TemplateReader, snapshot_details
    from mobileApp.maintenance import export_schedule
    from mobileApp.project_service import category_data
    from mobileApp.xlsx_package import sheet_revisions_for_document

    document = plan.workbook if plan.workbook_id else None
    markers = []
    if document is not None:
        with TemplateReader(document) as reader:
            for item in plan.markers.select_related('category'):
                markers.append({
                    'page': item.page, 'x': item.x, 'y': item.y, 'label': item.label,
                    'has_area': getattr(item, 'has_area', False),
                    'area_radius_x': getattr(item, 'area_radius_x', None),
                    'area_radius_y': getattr(item, 'area_radius_y', None),
                    'area_color': getattr(item, 'area_color', 'rgba(59, 130, 246, 0.25)'),
                    'workbook': 'w1' if item.sheet_name else None, 'sheet': item.sheet_name,
                    **({'sector_id': item.sector_id} if item.sector_id is not None else {}),
                    **category_data(item), **snapshot_details(item, reader), **export_schedule(item),
                })
    else:
        for item in plan.markers.select_related('category'):
            markers.append({
                'page': item.page, 'x': item.x, 'y': item.y, 'label': item.label,
                'has_area': getattr(item, 'has_area', False),
                'area_radius_x': getattr(item, 'area_radius_x', None),
                'area_radius_y': getattr(item, 'area_radius_y', None),
                'area_color': getattr(item, 'area_color', 'rgba(59, 130, 246, 0.25)'),
                'workbook': 'w1' if item.sheet_name else None, 'sheet': item.sheet_name,
                **({'sector_id': item.sector_id} if item.sector_id is not None else {}),
                **category_data(item), **export_schedule(item),
            })
    sheet_hashes = sheet_revisions_for_document(document) if document is not None else {}
    return manifest_sync_snapshot({
        'name': plan.name,
        'sectors': plan.sectors or [],
        'display_settings': plan.display_settings or {},
        'markers': markers,
    }, sheet_hashes=sheet_hashes)


def merge_project_conflict(base_snapshot, local_manifest, local_book_bytes, remote_manifest, remote_book_bytes, *, edit_sector_id=''):
    """Three-way merge non-conflicting project edits (e.g. concurrent button additions).

    Returns (merged_manifest, merged_book_bytes) or None if a manual conflict decision is required.
    """
    from django.core.exceptions import ValidationError
    from django.core.files.uploadedfile import SimpleUploadedFile
    from mobileApp.project_service import MAX_PROJECT_BYTES
    from mobileApp.views import validate_excel
    from mobileApp.xlsx_package import (
        append_sheet, arrange_sheets, remove_sheet, rename_sheet, sheet_names, sheet_revisions_bytes,
    )

    if not isinstance(base_snapshot, dict) or base_snapshot.get('duplicate_ids'):
        return None
    base_markers = base_snapshot.get('markers')
    if not isinstance(base_markers, dict):
        return None
    local_markers, local_dup = _index_markers(local_manifest.get('markers') or [])
    remote_markers, remote_dup = _index_markers(remote_manifest.get('markers') or [])
    if local_dup or remote_dup:
        return None

    local_sectors = local_manifest.get('sectors') or []
    remote_sectors = remote_manifest.get('sectors') or []
    local_display = local_manifest.get('display_settings') or {}
    remote_display = remote_manifest.get('display_settings') or {}
    local_name = str(local_manifest.get('name') or '')
    remote_name = str(remote_manifest.get('name') or '')

    base_sectors_hash = base_snapshot.get('sectors_hash', '')
    base_display_hash = base_snapshot.get('display_hash', '')
    base_name = str(base_snapshot.get('name') or '')

    l_sectors_ch = _hash_json(local_sectors) != base_sectors_hash
    r_sectors_ch = _hash_json(remote_sectors) != base_sectors_hash
    merged_sectors = local_sectors if l_sectors_ch else remote_sectors
    if l_sectors_ch and r_sectors_ch and _hash_json(local_sectors) != _hash_json(remote_sectors):
        base_sectors_by_id = base_snapshot.get('sectors_by_id')
        if (
            not isinstance(base_sectors_by_id, dict)
            or not isinstance(local_sectors, list)
            or not isinstance(remote_sectors, list)
            or not all(isinstance(s, dict) and isinstance(s.get('id'), str) and s.get('id') for s in local_sectors)
            or not all(isinstance(s, dict) and isinstance(s.get('id'), str) and s.get('id') for s in remote_sectors)
        ):
            return None
        l_sec = {s['id']: s for s in local_sectors}
        r_sec = {s['id']: s for s in remote_sectors}
        if len(l_sec) != len(local_sectors) or len(r_sec) != len(remote_sectors):
            return None
        merged_sectors = []
        for sid in dict.fromkeys([*r_sec.keys(), *l_sec.keys(), *base_sectors_by_id.keys()]):
            in_b_s = sid in base_sectors_by_id
            in_l_s = sid in l_sec
            in_r_s = sid in r_sec
            b_h = base_sectors_by_id.get(sid)
            l_h = _hash_json(l_sec[sid]) if in_l_s else None
            r_h = _hash_json(r_sec[sid]) if in_r_s else None
            if in_b_s and in_l_s and in_r_s:
                if l_h != b_h and r_h != b_h and l_h != r_h:
                    return None
                merged_sectors.append(dict(l_sec[sid] if l_h != b_h else r_sec[sid]))
            elif in_b_s and not in_l_s and in_r_s:
                if r_h != b_h:
                    return None
            elif in_b_s and in_l_s and not in_r_s:
                if l_h != b_h:
                    return None
            elif not in_b_s and in_l_s and not in_r_s:
                merged_sectors.append(dict(l_sec[sid]))
            elif not in_b_s and not in_l_s and in_r_s:
                merged_sectors.append(dict(r_sec[sid]))
            elif not in_b_s and in_l_s and in_r_s:
                if l_h != r_h:
                    return None
                merged_sectors.append(dict(r_sec[sid]))

    l_display_ch = _hash_json(local_display) != base_display_hash
    r_display_ch = _hash_json(remote_display) != base_display_hash
    merged_display = local_display if l_display_ch else remote_display
    if l_display_ch and r_display_ch and _hash_json(local_display) != _hash_json(remote_display):
        base_display_by_key = base_snapshot.get('display_by_key')
        if not isinstance(base_display_by_key, dict) or not isinstance(local_display, dict) or not isinstance(remote_display, dict):
            return None
        merged_display = {}
        for dkey in dict.fromkeys([*remote_display.keys(), *local_display.keys(), *base_display_by_key.keys()]):
            in_b_d = dkey in base_display_by_key
            in_l_d = dkey in local_display
            in_r_d = dkey in remote_display
            b_dh = base_display_by_key.get(dkey)
            l_dh = _hash_json(local_display[dkey]) if in_l_d else None
            r_dh = _hash_json(remote_display[dkey]) if in_r_d else None
            if in_b_d and in_l_d and in_r_d:
                if l_dh != b_dh and r_dh != b_dh and l_dh != r_dh:
                    return None
                merged_display[dkey] = local_display[dkey] if l_dh != b_dh else remote_display[dkey]
            elif in_b_d and not in_l_d and in_r_d:
                if r_dh != b_dh:
                    return None
            elif in_b_d and in_l_d and not in_r_d:
                if l_dh != b_dh:
                    return None
            elif not in_b_d and in_l_d and not in_r_d:
                merged_display[dkey] = local_display[dkey]
            elif not in_b_d and not in_l_d and in_r_d:
                merged_display[dkey] = remote_display[dkey]
            elif not in_b_d and in_l_d and in_r_d:
                if l_dh != r_dh:
                    return None
                merged_display[dkey] = remote_display[dkey]

    l_name_ch = local_name != base_name
    r_name_ch = remote_name != base_name
    if l_name_ch and r_name_ch and local_name != remote_name:
        return None

    if edit_sector_id and (l_sectors_ch or l_display_ch or l_name_ch):
        return None

    merged_markers = []
    added_local_markers = []
    removed_local_sheets = set()
    all_uids = list(dict.fromkeys([*remote_markers.keys(), *local_markers.keys(), *base_markers.keys()]))
    for uid in all_uids:
        in_b = uid in base_markers
        in_l = uid in local_markers
        in_r = uid in remote_markers
        b_dig = base_markers.get(uid)
        l_dig = marker_digest(local_markers[uid]) if in_l else None
        r_dig = marker_digest(remote_markers[uid]) if in_r else None

        if edit_sector_id:
            changed_locally = (in_b != in_l) or (in_b and in_l and l_dig != b_dig)
            if changed_locally:
                l_sector = str(local_markers[uid].get('sector_id') or '') if in_l else ''
                r_sector = str(remote_markers[uid].get('sector_id') or '') if in_r else ''
                if in_l and l_sector != edit_sector_id:
                    return None
                if not in_l and in_r and r_sector != edit_sector_id:
                    return None

        if in_b and in_l and in_r:
            l_ch = l_dig != b_dig
            r_ch = r_dig != b_dig
            if l_ch and r_ch and l_dig != r_dig:
                base_fields = (base_snapshot.get('marker_fields') or {}).get(uid)
                if not isinstance(base_fields, dict):
                    return None
                l_fields = _marker_field_hashes(local_markers[uid])
                r_fields = _marker_field_hashes(remote_markers[uid])
                chosen = {}
                if 'workbook' in remote_markers[uid]:
                    chosen['workbook'] = remote_markers[uid]['workbook']
                elif 'workbook' in local_markers[uid]:
                    chosen['workbook'] = local_markers[uid]['workbook']
                for fkey in dict.fromkeys([*remote_markers[uid].keys(), *local_markers[uid].keys(), *base_fields.keys()]):
                    if fkey == 'workbook':
                        continue
                    in_b_f = fkey in base_fields
                    in_l_f = fkey in l_fields
                    in_r_f = fkey in r_fields
                    b_fh = base_fields.get(fkey)
                    l_fh = l_fields.get(fkey)
                    r_fh = r_fields.get(fkey)
                    if in_b_f and in_l_f and in_r_f:
                        if l_fh != b_fh and r_fh != b_fh and l_fh != r_fh:
                            return None
                        chosen[fkey] = local_markers[uid][fkey] if l_fh != b_fh else remote_markers[uid][fkey]
                    elif in_b_f and not in_l_f and in_r_f:
                        if r_fh != b_fh:
                            return None
                    elif in_b_f and in_l_f and not in_r_f:
                        if l_fh != b_fh:
                            return None
                    elif not in_b_f and in_l_f and not in_r_f:
                        chosen[fkey] = local_markers[uid][fkey]
                    elif not in_b_f and not in_l_f and in_r_f:
                        chosen[fkey] = remote_markers[uid][fkey]
                    elif not in_b_f and in_l_f and in_r_f:
                        if l_fh != r_fh:
                            return None
                        chosen[fkey] = remote_markers[uid][fkey]
                merged_markers.append(chosen)
            else:
                chosen = dict(local_markers[uid] if l_ch else remote_markers[uid])
                merged_markers.append(chosen)
        elif in_b and not in_l and in_r:
            if r_dig != b_dig:
                return None
            old_sheet = str(remote_markers[uid].get('sheet') or '').strip()
            if old_sheet:
                removed_local_sheets.add(old_sheet)
        elif in_b and in_l and not in_r:
            if l_dig != b_dig:
                return None
        elif not in_b and in_l and not in_r:
            added = dict(local_markers[uid])
            added_local_markers.append(added)
            merged_markers.append(added)
        elif not in_b and not in_l and in_r:
            merged_markers.append(dict(remote_markers[uid]))
        elif not in_b and in_l and in_r:
            if l_dig != r_dig:
                if uid.startswith('sh:'):
                    merged_markers.append(dict(remote_markers[uid]))
                    added = dict(local_markers[uid])
                    added['_force_new_sheet'] = True
                    added_local_markers.append(added)
                    merged_markers.append(added)
                    continue
                return None
            merged_markers.append(dict(remote_markers[uid]))

    if len(merged_markers) > 5000:
        return None

    base_sheet_hashes = base_snapshot.get('sheet_hashes') or {}
    local_sheet_hashes = sheet_revisions_bytes(local_book_bytes)
    remote_sheet_hashes = sheet_revisions_bytes(remote_book_bytes)
    local_sheets_meta = {
        row['name']: dict(row)
        for row in (local_manifest.get('sheets') or [])
        if isinstance(row, dict) and isinstance(row.get('name'), str)
    }
    merged_sheets = [dict(row) for row in (remote_manifest.get('sheets') or []) if isinstance(row, dict)]
    merged_sheets_by_name = {row['name']: row for row in merged_sheets if isinstance(row.get('name'), str)}
    merged_book_bytes = bytes(remote_book_bytes)
    copied_sheet_map = {}

    for added in added_local_markers:
        force_new_sheet = bool(added.pop('_force_new_sheet', False))
        orig_sheet = str(added.get('sheet') or '').strip()
        if not orig_sheet:
            continue
        if force_new_sheet:
            if orig_sheet not in local_sheet_hashes:
                return None
            merged_book_bytes, actual_name = append_sheet(merged_book_bytes, local_book_bytes, orig_sheet, requested=orig_sheet)
            added['sheet'] = actual_name
            meta_row = dict(local_sheets_meta.get(orig_sheet) or {
                'name': actual_name, 'is_listing': False, 'is_primary': False, 'is_protected': False, 'listing_order': 0,
            })
            meta_row['name'] = actual_name
            merged_sheets.append(meta_row)
            merged_sheets_by_name[actual_name] = meta_row
            continue
        if orig_sheet in copied_sheet_map:
            added['sheet'] = copied_sheet_map[orig_sheet]
            continue
        if orig_sheet not in local_sheet_hashes:
            return None
        if orig_sheet not in remote_sheet_hashes:
            merged_book_bytes, actual_name = append_sheet(merged_book_bytes, local_book_bytes, orig_sheet, requested=orig_sheet)
            copied_sheet_map[orig_sheet] = actual_name
            added['sheet'] = actual_name
            meta_row = dict(local_sheets_meta.get(orig_sheet) or {
                'name': actual_name, 'is_listing': False, 'is_primary': False, 'is_protected': False, 'listing_order': 0,
            })
            meta_row['name'] = actual_name
            merged_sheets.append(meta_row)
            merged_sheets_by_name[actual_name] = meta_row
        elif orig_sheet not in base_sheet_hashes:
            if local_sheet_hashes[orig_sheet] == remote_sheet_hashes[orig_sheet]:
                copied_sheet_map[orig_sheet] = orig_sheet
            else:
                merged_book_bytes, actual_name = append_sheet(merged_book_bytes, local_book_bytes, orig_sheet, requested=orig_sheet)
                copied_sheet_map[orig_sheet] = actual_name
                added['sheet'] = actual_name
                meta_row = dict(local_sheets_meta.get(orig_sheet) or {
                    'name': actual_name, 'is_listing': False, 'is_primary': False, 'is_protected': False, 'listing_order': 0,
                })
                meta_row['name'] = actual_name
                merged_sheets.append(meta_row)
                merged_sheets_by_name[actual_name] = meta_row

    for name in list(base_sheet_hashes.keys()):
        if name not in local_sheet_hashes or name not in remote_sheet_hashes:
            continue
        l_sh_ch = local_sheet_hashes[name] != base_sheet_hashes[name]
        r_sh_ch = remote_sheet_hashes[name] != base_sheet_hashes[name]
        if l_sh_ch and r_sh_ch and local_sheet_hashes[name] != remote_sheet_hashes[name]:
            return None
        if l_sh_ch and not r_sh_ch:
            original_order = sheet_names(merged_book_bytes)
            merged_book_bytes, tmp_name = append_sheet(merged_book_bytes, local_book_bytes, name, requested=f'__rb_{uuid4().hex[:8]}')
            merged_book_bytes = remove_sheet(merged_book_bytes, name)
            merged_book_bytes = rename_sheet(merged_book_bytes, tmp_name, name)
            if original_order:
                merged_book_bytes = arrange_sheets(merged_book_bytes, {}, original_order)

    used_sheets = {str(m.get('sheet') or '').strip() for m in merged_markers if m.get('sheet')}
    for name in removed_local_sheets:
        if name in used_sheets:
            continue
        sheet_row = merged_sheets_by_name.get(name)
        if sheet_row and (sheet_row.get('is_listing') or sheet_row.get('is_primary') or sheet_row.get('is_protected')):
            continue
        current_names = sheet_names(merged_book_bytes)
        if name in current_names and len(current_names) >= 2:
            merged_book_bytes = remove_sheet(merged_book_bytes, name)
            merged_sheets = [row for row in merged_sheets if row.get('name') != name]
            merged_sheets_by_name.pop(name, None)

    if len(merged_sheets) > 5001:
        return None
    wb_name = next(
        (row.get('name') for row in (remote_manifest.get('workbooks') or []) if isinstance(row, dict) and row.get('key') == remote_manifest.get('workbook')),
        None,
    ) or 'workbook.xlsx'
    try:
        validated = set(validate_excel(SimpleUploadedFile(wb_name, merged_book_bytes), max_bytes=MAX_PROJECT_BYTES, fast=True))
    except (ValidationError, BadZipFile, ValueError, KeyError, OSError):
        return None
    if any(m.get('sheet') and m['sheet'] not in validated for m in merged_markers):
        return None
    actual_names = sheet_names(merged_book_bytes)
    merged_sheets_by_name = {row['name']: row for row in merged_sheets if row.get('name') in validated}
    ordered_sheets = [
        merged_sheets_by_name.get(name, {
            'name': name, 'is_listing': False, 'is_primary': False, 'is_protected': False, 'listing_order': 0,
        })
        for name in actual_names
    ]
    merged_manifest = {
        **remote_manifest,
        'name': local_name if l_name_ch else remote_name,
        'sectors': merged_sectors,
        'display_settings': merged_display,
        'markers': merged_markers,
        'sheets': ordered_sheets,
    }
    return merged_manifest, merged_book_bytes


def reference_metadata_for(item, *, previous_meta=None, plan=None, manifest=None, source_md5='', source_size=0,
                           workbook_md5='', edge_sheet_hashes=None, live_info=None):
    from mobileApp.xlsx_package import sheet_revisions_for_document

    prev = dict(previous_meta or {})
    metadata = {**prev, **item}
    source_meta = item.get('sourceMetadata') or {}
    wb_meta = item.get('workbookMetadata') or {}
    resolved_src_md5 = str(source_md5 or item.get('source_md5') or source_meta.get('md5Checksum') or prev.get('source_md5') or '').lower()
    resolved_src_sha256 = str(source_meta.get('sha256Checksum') or prev.get('source_sha256') or '').lower()
    resolved_src_size = int(source_size or item.get('source_size') or source_meta.get('size') or prev.get('source_size') or (plan.size if plan else 0) or 0)
    resolved_wb_md5 = str(workbook_md5 or item.get('workbook_md5') or wb_meta.get('md5Checksum') or prev.get('workbook_md5') or '').lower()
    if resolved_src_md5:
        metadata['source_md5'] = resolved_src_md5
    if resolved_src_sha256:
        metadata['source_sha256'] = resolved_src_sha256
    if resolved_src_size:
        metadata['source_size'] = resolved_src_size
    if resolved_wb_md5:
        metadata['workbook_md5'] = resolved_wb_md5
    wb_remote_md5 = str(wb_meta.get('md5Checksum') or '').lower()
    wb_remote_sha256 = str(wb_meta.get('sha256Checksum') or '').lower()
    wb_remote_size = int(wb_meta.get('size') or 0)
    if wb_remote_md5 and wb_remote_sha256 and wb_remote_size > 0:
        metadata['remote_workbook_info'] = {
            'size': wb_remote_size, 'md5': wb_remote_md5, 'sha256': wb_remote_sha256,
        }
    elif isinstance(prev.get('remote_workbook_info'), dict):
        metadata['remote_workbook_info'] = dict(prev['remote_workbook_info'])
    local_sheet_hashes = None
    if plan is not None:
        if plan.source:
            metadata['source_name'] = plan.source.name
        if plan.workbook_id:
            metadata['workbook_id'] = plan.workbook_id
            metadata['workbook_revision'] = plan.workbook.revision
            ref = plan.workbook.__dict__.get('content')
            if isinstance(ref, str) and len(Path(ref).stem) == 64:
                sha_hex = Path(ref).stem.lower()
                metadata['workbook_sha256'] = sha_hex
                metadata['local_workbook_sha256'] = sha_hex
            local_sheet_hashes = sheet_revisions_for_document(plan.workbook)
            if isinstance(edge_sheet_hashes, dict) and edge_sheet_hashes:
                metadata['edge_sheet_hashes'] = edge_sheet_hashes
                metadata['local_sheet_hashes'] = local_sheet_hashes
    elif prev.get('local_workbook_sha256'):
        metadata['local_workbook_sha256'] = prev['local_workbook_sha256']
    if manifest is not None:
        metadata['sync_base'] = manifest_sync_snapshot(manifest, sheet_hashes=local_sheet_hashes or {})
    elif plan is not None:
        metadata['sync_base'] = plan_sync_snapshot(plan)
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
