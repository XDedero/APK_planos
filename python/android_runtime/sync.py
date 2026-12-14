"""Portable legacy reader and the device publication protocol."""
from concurrent.futures import ThreadPoolExecutor
import json,tempfile,zipfile
from pathlib import Path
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


def download_project_files(item, temporary, *, client=None):
    remote = client or request
    source=Path(temporary)/'source.pdf';book=Path(temporary)/'book.xlsx'
    metadata_rev = item.get('metadata_revision') or ''
    fetch_metadata = bool(metadata_rev) and not item.get('archive')
    metadata_future = None
    with ThreadPoolExecutor(max_workers=3 if fetch_metadata else 2) as pool:
        pdf_future = pool.submit(remote, '/files/' + item['source'], output=source)
        book_future = pool.submit(remote, '/files/' + item['workbook'], output=book)
        if fetch_metadata:
            metadata_future = pool.submit(remote, '/projects/' + item['id'] + '/metadata')
        pdf_future.result()
        book_future.result()
    remote_metadata = None
    if metadata_future is not None:
        remote_metadata = metadata_future.result()
    manifest=item.get('manifest')
    if not manifest:
        from .portable import read_manifest
        manifest=read_manifest(book,source=source,project_key=item['projectKey'])
    source_bytes = source.read_bytes()
    book_bytes = book.read_bytes()
    if manifest:
        if remote_metadata is not None:
            manifest = _overlay_remote_metadata(manifest, remote_metadata, book_bytes)
        return manifest, source_bytes, book_bytes
    if not manifest:
        # Older published pairs can use their saved metadata from Supabase.
        # Never silently replace existing buttons or sectors with empty lists.
        metadata=remote_metadata if remote_metadata is not None else remote('/projects/'+item['id']+'/metadata')
        from mobileApp.xlsx_package import sheet_names
        sheets=sheet_names(book_bytes)
        workbook_name = (item.get('workbookMetadata') or {}).get('name')
        if not isinstance(workbook_name, str) or not workbook_name.lower().endswith('.xlsx') or len(workbook_name) > 255:
            workbook_name = Path(item['name']).stem[:250] + '.xlsx'
        markers=metadata['markers']
        used={marker.get('sheet') for marker in markers}
        listings=[name for name in sheets if name not in used and name.casefold().startswith('listado')]
        valid_sheets = set(sheets)
        listing_set = set(listings)
        markers=_normalize_remote_markers(markers, valid_sheets, listing_set, source=metadata.get('source') or 'mirror')
        manifest={'format':'motor-plan-project','version':3,'kind':'pdf','name':metadata.get('name') or item['name'],
                  'source':'plan/source.pdf','markers':markers,'display_settings':metadata.get('display_settings',{}),'sectors':metadata.get('sectors',[]),
                  'owner_username':item.get('owner_username',''),'workbook':'w1','workbook_mode':metadata.get('plan_mode') or 'imported',
                  'listing':'w1','listing_name':workbook_name,'sheets':[],
                  'workbooks':[{'key':'w1','name':workbook_name,'path':'workbooks/w1.xlsx','origin_uuid':None}]}
        manifest['sheets']=[{'name':name,'is_listing':name in listings,'is_primary':bool(listings and name==listings[0]),
                            'is_protected':bool(listings and name==listings[0]),
                            'listing_order':listings.index(name)+1 if name in listings else 0} for name in sheets]
        saved_sheets=metadata.get('sheets')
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
            manifest['listing']=None
        listing_set = set(listings)
        manifest['markers'] = _normalize_remote_markers(
            metadata['markers'], valid_sheets, listing_set, source=metadata.get('source') or 'mirror',
        )
    return manifest, source_bytes, book_bytes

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
