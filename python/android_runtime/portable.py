import json,base64,hashlib
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET
from defusedxml.ElementTree import fromstring as safe_xml
from defusedxml.common import DefusedXmlException
from zipfile import ZipFile
from django.core.exceptions import ValidationError

PROJECT_PART='customXml/reloncavi-project.xml'
CATALOG_PART='customXml/reloncavi-pieces.xml'

MAX_METADATA=8*1024*1024
MAX_UNPACKED=250*1024*1024

def workbook_digest(archive):
    """Same digest as scripts/cloud-workbook.js, without rewriting the XLSX."""
    entries=archive.infolist()
    if len({info.filename for info in entries})!=len(entries) or sum(info.file_size for info in entries)>MAX_UNPACKED:
        raise ValidationError('El Excel contiene un paquete repetido o demasiado grande.')
    digest=hashlib.sha256()
    # JavaScript sorts strings by UTF-16 code units.
    for info in sorted(entries,key=lambda info:info.filename.encode('utf-16-be')):
        if info.is_dir() or info.filename in (PROJECT_PART,'xl/_rels/workbook.xml.rels','[Content_Types].xml'):
            continue
        digest.update(json.dumps([info.filename,info.file_size],ensure_ascii=False,separators=(',',':')).encode())
        with archive.open(info) as stream:
            while chunk:=stream.read(1024*1024):
                digest.update(chunk)
    return digest.hexdigest()

def read_manifest(path, *, source, project_key):
    """Unwrap and verify the exact PDF/XLSX pair written by the PWA."""
    with ZipFile(path) as z:
        if PROJECT_PART not in z.namelist():
            return None
        try:
            if z.getinfo(PROJECT_PART).file_size>MAX_METADATA*2:
                raise ValueError('Metadata too large')
            value=safe_xml(z.read(PROJECT_PART))
            if value.tag!='{urn:reloncavi:project:1}project' or list(value):
                raise ValueError('Invalid project part')
            raw=base64.b64decode(value.text or '',validate=True)
            if len(raw)>MAX_METADATA:
                raise ValueError('Metadata too large')
            metadata=json.loads(raw.decode('utf-8'))
            if (not isinstance(metadata,dict) or type(metadata.get('version')) is not int
                    or metadata['version']!=1 or metadata.get('projectKey')!=project_key):
                raise ValueError('Invalid project identity')
            with Path(source).open('rb') as stream:
                source_digest=hashlib.file_digest(stream,'sha256').hexdigest()
            if metadata.get('pdfSha256')!=source_digest or metadata.get('workbookSha256')!=workbook_digest(z):
                raise ValidationError('El PDF, el Excel y los botones no pertenecen al mismo guardado. Vuelve a abrir el proyecto para obtener su versión completa.')
            manifest=metadata.get('manifest')
            if (not isinstance(manifest,dict) or manifest.get('format')!='motor-plan-project'
                    or manifest.get('version')!=3 or manifest.get('kind')!='pdf'):
                raise ValueError('Invalid project manifest')
            return manifest
        except ValidationError:
            raise
        except (ValueError,TypeError,KeyError,UnicodeError,ET.ParseError,DefusedXmlException) as exc:
            raise ValidationError('La configuración de proyecto incluida en el Excel no es válida.') from exc

def attach_manifest(path,manifest,source,project_key,*,source_sha256=None):
    """Write the same envelope as the PWA in a single ZIP pass, preserving every worksheet byte."""
    import re
    from zipfile import ZIP_DEFLATED,ZIP_STORED,ZipInfo

    part='customXml/reloncavi-project.xml';rels='xl/_rels/workbook.xml.rels'
    media_stored_exts=('.png','.jpg','.jpeg','.gif','.webp')
    path=Path(path)
    if source_sha256:
        source_hash=source_sha256
    else:
        with Path(source).open('rb') as stream:
            source_hash=hashlib.file_digest(stream,'sha256').hexdigest()
    temporary=path.with_suffix('.publishing.xlsx')
    try:
        with ZipFile(path) as original:
            entries=original.infolist()
            if len({info.filename for info in entries})!=len(entries) or sum(info.file_size for info in entries)>MAX_UNPACKED:
                raise ValidationError('El Excel contiene un paquete repetido o demasiado grande.')
            digest=hashlib.sha256()
            relations='<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"></Relationships>'
            types=''
            with ZipFile(temporary,'w',ZIP_DEFLATED,compresslevel=1) as output:
                # JavaScript sorts strings by UTF-16 code units; hashing in this order matches cloud-workbook.js.
                for info in sorted(entries,key=lambda item:item.filename.encode('utf-16-be')):
                    name=info.filename
                    if name==part:
                        continue
                    data=None if info.is_dir() else original.read(info)
                    if name==rels:
                        if data is not None:
                            relations=data.decode()
                        continue
                    if name=='[Content_Types].xml':
                        if data is not None:
                            types=data.decode()
                        continue
                    if info.is_dir():
                        continue
                    digest.update(json.dumps([name,info.file_size],ensure_ascii=False,separators=(',',':')).encode())
                    digest.update(data)
                    out_info=ZipInfo(name,date_time=info.date_time)
                    out_info.external_attr=info.external_attr
                    lower=name.lower()
                    if lower.startswith('xl/media/') and lower.endswith(media_stored_exts):
                        out_info.compress_type=ZIP_STORED
                        output.writestr(out_info,data)
                    else:
                        out_info.compress_type=ZIP_DEFLATED
                        output.writestr(out_info,data,compress_type=ZIP_DEFLATED,compresslevel=1)
                envelope={'version':1,'projectKey':project_key,'pdfSha256':source_hash,
                          'workbookSha256':digest.hexdigest(),'manifest':manifest}
                raw=json.dumps(envelope,ensure_ascii=False,separators=(',',':')).encode()
                if len(raw)>MAX_METADATA:
                    raise ValidationError('La configuración del proyecto supera el tamaño permitido.')
                def append(xml,root,tag,attributes):
                    match=re.search(r'<((?:[\w.-]+:)?)'+root+r'\b',xml)
                    if not match:raise ValidationError('Las relaciones del Excel no son válidas.')
                    prefix=match.group(1);closing=f'</{prefix}{root}>';element=f'<{prefix}{tag} {attributes}/>'
                    if closing in xml:return xml.replace(closing,element+closing)
                    return re.sub(r'(<'+prefix+root+r'\b[^<>]*?)/>',lambda m:m[1]+'>'+element+closing,xml,count=1)
                if '../'+part not in relations:
                    identifier='reloncaviProject'
                    while '"'+identifier+'"' in relations:identifier+='_'
                    relations=append(relations,'Relationships','Relationship',f'Id="{identifier}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/customXml" Target="../{part}"')
                if '/'+part not in types:
                    types=append(types,'Types','Override',f'PartName="/{part}" ContentType="application/xml"')
                def write(name,content):
                    info=ZipInfo(name,date_time=(2000,1,1,0,0,0));info.compress_type=ZIP_DEFLATED
                    output.writestr(info,content)
                write(rels,relations.encode());write('[Content_Types].xml',types.encode())
                xml=ET.Element('project',xmlns='urn:reloncavi:project:1');xml.text=base64.b64encode(raw).decode()
                write(part,ET.tostring(xml,encoding='utf-8',xml_declaration=True))
        temporary.replace(path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise

def export_catalog():
    from mobileApp.models import SavedPiece,PieceDeletion
    from mobileApp.xlsx_package import append_sheet,write_sheet_origins,package
    from mobileApp.motor_service import template_bytes
    from openpyxl import Workbook,load_workbook
    from mobileApp.xlsx_package import sheet_names,remove_sheet
    workbook=Workbook();workbook.active.title='Sin piezas'
    stream=BytesIO();workbook.save(stream);content=stream.getvalue()
    index=[]
    for piece in SavedPiece.objects.select_related('workbook','category').order_by('id'):
        if not piece.workbook_id:
            continue
        from mobileApp.workbook_service import document_sheets
        source=piece.workbook.content
        source_name=sheet_names(source)[0]
        requested=(str(piece.category.name)+'-'+piece.name)[:31]
        content,new_name=append_sheet(content,source,source_name,requested)
        index.append({'id':str(piece.uuid),'name':piece.name,'category_id':str(piece.category_id),
                      'category':piece.category.name,'sheet':new_name,'fingerprint':piece.fingerprint})
    if index and 'Sin piezas' in sheet_names(content):
        content=remove_sheet(content,'Sin piezas')
    source=ZipFile(BytesIO(content));result=BytesIO()
    with source,ZipFile(result,'w') as out:
        for info in source.infolist():
            if info.filename!=CATALOG_PART:
                out.writestr(info,source.read(info.filename))
        root=ET.Element('pieces',xmlns='urn:reloncavi:pieces:1');root.text=base64.b64encode(json.dumps(index,ensure_ascii=False).encode()).decode()
        out.writestr(CATALOG_PART,ET.tostring(root,encoding='utf-8',xml_declaration=True))
    return index,result.getvalue()
