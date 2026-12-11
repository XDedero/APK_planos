"""Portable legacy reader and the device publication protocol."""
from concurrent.futures import ThreadPoolExecutor
import json,tempfile,zipfile
from pathlib import Path
from .cloud import request,CloudError
from .publication import synchronize,publish_project,upload_file

def download_project_files(item, temporary, *, client=None):
    remote = client or request
    source=Path(temporary)/'source.pdf';book=Path(temporary)/'book.xlsx'
    with ThreadPoolExecutor(max_workers=2) as pool:
        pdf_future = pool.submit(remote, '/files/' + item['source'], output=source)
        book_future = pool.submit(remote, '/files/' + item['workbook'], output=book)
        pdf_future.result()
        book_future.result()
    manifest=item.get('manifest')
    if not manifest:
        from .portable import read_manifest
        manifest=read_manifest(book,source=source,project_key=item['projectKey'])
    source_bytes = source.read_bytes()
    book_bytes = book.read_bytes()
    if not manifest:
        # Older published pairs can use their saved metadata from Supabase.
        # Never silently replace existing buttons or sectors with empty lists.
        metadata=remote('/projects/'+item['id']+'/metadata')
        from mobileApp.xlsx_package import sheet_names
        sheets=sheet_names(book_bytes)
        workbook_name = (item.get('workbookMetadata') or {}).get('name')
        if not isinstance(workbook_name, str) or not workbook_name.lower().endswith('.xlsx') or len(workbook_name) > 255:
            workbook_name = Path(item['name']).stem[:250] + '.xlsx'
        markers=metadata['markers']
        used={marker.get('sheet') for marker in markers}
        listings=[name for name in sheets if name not in used and name.casefold().startswith('listado')]
        markers=[{**marker,'sheet':marker.get('sheet') or '',
                  'workbook':'w1' if marker.get('sheet') else None} for marker in markers]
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
