"""Inspect, flatten, compress and pre-stage device spreadsheet files."""

import csv
from io import BytesIO, StringIO
import json
from pathlib import Path
import posixpath
import re
import time
import unicodedata
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED

from django.conf import settings
from django.core.exceptions import ValidationError
from openpyxl import Workbook
from openpyxl.utils.cell import range_boundaries
from openpyxl.utils.exceptions import IllegalCharacterError

MAX_CSV_CELLS = 500_000
STAGED_MAX_AGE_SECONDS = 1800
STAGED_MAX_FILES = 20
_IMAGE_COMPRESS_THRESHOLD = 200 * 1024
_IMAGE_MAX_DIM = 1280

_XML_PREFIX = r'(?:[A-Za-z_][\w.-]*:)?'
_CELL_XML = re.compile(r'<(?P<tag>' + _XML_PREFIX + r'c)\b(?P<attrs>[^>]*?)(?:\s*/>|>(?P<body>.*?)</(?P=tag)\s*>)', re.S)
_FORMULA_XML = re.compile(r'<(?P<tag>' + _XML_PREFIX + r'f)\b[^>]*?(?:\s*/>|>.*?</(?P=tag)\s*>)', re.S)
_VALUE_XML = re.compile(r'<(?P<tag>' + _XML_PREFIX + r'v)\b[^>]*?(?:\s*/>|>(?P<body>.*?)</(?P=tag)\s*>)', re.S)
_TYPE_ATTR = re.compile(r'\s+t\s*=\s*([\'"])(.*?)\1')

_MOTOR_LABELS = {
    (6, 2): 'ficha de identificacion de equipos',
    (18, 2): 'marca',
    (19, 2): 'modelo',
    (20, 2): 'no de serie',
    (33, 2): 'mediciones',
    (64, 2): 'observaciones',
}
_MOTOR_FIELDS = [
    'D10:E10', 'G10:H10', 'D11:H11',
    *(f'C{row}:G{row}' for row in range(18, 30)),
    'D30:G30', 'B65:K72',
]
_LISTING_LABELS = {
    (7, 2): 'no motor',
    (7, 3): 'especificaciones del motor',
    (7, 6): 'sector',
}
_AFTER_MERGES = {
    'phoneticPr', 'conditionalFormatting', 'dataValidations', 'hyperlinks', 'printOptions', 'pageMargins',
    'pageSetup', 'headerFooter', 'rowBreaks', 'colBreaks', 'customProperties', 'cellWatches', 'ignoredErrors',
    'smartTags', 'drawing', 'legacyDrawing', 'legacyDrawingHF', 'picture', 'oleObjects', 'controls',
    'webPublishItems', 'tableParts', 'extLst',
}


def _normalize_label(value):
    text = unicodedata.normalize('NFKD', '' if value is None else str(value))
    text = ''.join(ch for ch in text if not unicodedata.combining(ch)).lower().replace('n°', 'no')
    text = re.sub(r'[^a-z0-9\s]', '', text).strip()
    return re.sub(r'\s+', ' ', text)


def _strip_sheet_formulas(payload):
    if b'<f' not in payload and b':f' not in payload:
        return payload
    try:
        xml = payload.decode('utf-8-sig')
    except UnicodeDecodeError:
        return payload

    def replace_cell(match):
        body = match['body']
        if not body or not _FORMULA_XML.search(body):
            return match[0]
        prefix = match['tag'][:-1]
        attrs = match['attrs']
        t_match = _TYPE_ATTR.search(attrs)
        cell_type = t_match.group(2) if t_match else None
        cleaned_body = _FORMULA_XML.sub('', body)
        v_match = _VALUE_XML.search(cleaned_body)
        v_body = v_match.group('body') if v_match else None

        if v_match is None or v_body is None or v_body == '':
            if v_match is not None:
                cleaned_body = cleaned_body[:v_match.start()] + cleaned_body[v_match.end():]
            attrs = _TYPE_ATTR.sub('', attrs)
        elif cell_type == 'str':
            attrs = _TYPE_ATTR.sub(' t="inlineStr"', attrs)
            inline = f'<{prefix}is><{prefix}t xml:space="preserve">{v_body}</{prefix}t></{prefix}is>'
            cleaned_body = cleaned_body[:v_match.start()] + inline + cleaned_body[v_match.end():]

        if not cleaned_body:
            return f'<{match["tag"]}{attrs}/>'
        return f'<{match["tag"]}{attrs}>{cleaned_body}</{match["tag"]}>'

    updated = _CELL_XML.sub(replace_cell, xml)
    return updated.encode('utf-8')


def flatten_xlsx_formulas(content):
    """Strip formula tags while retaining Excel's cached static values and all styles/drawings."""
    raw = bytes(content)
    try:
        with ZipFile(BytesIO(raw)) as archive:
            names = archive.namelist()
            parts = {name: archive.read(name) for name in names}
    except (BadZipFile, KeyError, OSError):
        return raw

    changed = False
    for name in list(names):
        lower = name.lower()
        if lower.startswith('xl/worksheets/') and lower.endswith('.xml'):
            stripped = _strip_sheet_formulas(parts[name])
            if stripped != parts[name]:
                parts[name] = stripped
                changed = True

    by_lower = {name.lower(): name for name in names}
    calc_chain = by_lower.get('xl/calcchain.xml')
    if calc_chain:
        parts.pop(calc_chain, None)
        names = [n for n in names if n != calc_chain]
        changed = True
        rels_path = by_lower.get('xl/_rels/workbook.xml.rels')
        if rels_path:
            try:
                rels_root = ET.fromstring(parts[rels_path])
                for rel in list(rels_root):
                    if (rel.get('Type') or '').lower().endswith('/calcchain') or 'calcchain.xml' in (rel.get('Target') or '').lower():
                        rels_root.remove(rel)
                parts[rels_path] = ET.tostring(rels_root, encoding='utf-8', xml_declaration=True)
            except ET.ParseError:
                pass
        ct_path = by_lower.get('[content_types].xml')
        if ct_path:
            try:
                ct_root = ET.fromstring(parts[ct_path])
                for item in list(ct_root):
                    if (item.get('PartName') or '').lower() == '/xl/calcchain.xml':
                        ct_root.remove(item)
                parts[ct_path] = ET.tostring(ct_root, encoding='utf-8', xml_declaration=True)
            except ET.ParseError:
                pass

    if not changed:
        return raw
    output = BytesIO()
    with ZipFile(output, 'w', compression=ZIP_DEFLATED) as out_zip:
        for name in names:
            out_zip.writestr(name, parts[name])
    return output.getvalue()


def _reencode_raster_image(raw_bytes, ext):
    from PIL import Image, ImageOps

    with Image.open(BytesIO(raw_bytes)) as opened:
        img = ImageOps.exif_transpose(opened)
        if max(img.size) > _IMAGE_MAX_DIM:
            img.thumbnail((_IMAGE_MAX_DIM, _IMAGE_MAX_DIM), Image.Resampling.LANCZOS)

        has_alpha = False
        if img.mode in ('RGBA', 'LA'):
            extrema = img.getextrema()[-1]
            has_alpha = extrema[0] < 255
        elif img.mode == 'P' and 'transparency' in img.info:
            rgba = img.convert('RGBA')
            has_alpha = rgba.getextrema()[3][0] < 255
            img = rgba

        out = BytesIO()
        if ext in ('.jpg', '.jpeg') or not has_alpha:
            if img.mode != 'RGB':
                if img.mode in ('RGBA', 'LA', 'P'):
                    bg = Image.new('RGB', img.size, (255, 255, 255))
                    rgba = img.convert('RGBA')
                    bg.paste(rgba, mask=rgba.split()[3])
                    img = bg
                else:
                    img = img.convert('RGB')
            img.save(out, format='JPEG', quality=80, optimize=True)
            return out.getvalue(), '.jpg'
        img.save(out, format='PNG', optimize=True)
        return out.getvalue(), '.png'


def compress_workbook_images(content):
    """Shrink oversized embedded photos in xl/media/* while leaving small assets untouched."""
    raw = bytes(content)
    with ZipFile(BytesIO(raw)) as archive:
        names = archive.namelist()
        candidates = [
            info for info in archive.infolist()
            if info.filename.startswith('xl/media/')
            and Path(info.filename).suffix.lower() in ('.png', '.jpg', '.jpeg', '.bmp', '.webp')
            and info.file_size > _IMAGE_COMPRESS_THRESHOLD
        ]
        if not candidates:
            return raw
        parts = {name: archive.read(name) for name in names}

    renames = {}
    used_names = set(names)
    changed = False
    for info in candidates:
        name = info.filename
        orig = parts[name]
        if len(orig) <= _IMAGE_COMPRESS_THRESHOLD:
            continue
        ext = Path(name).suffix.lower()
        try:
            compressed, target_ext = _reencode_raster_image(orig, ext)
        except Exception:
            continue
        if len(compressed) >= int(len(orig) * 0.88):
            continue
        changed = True
        if target_ext == ext or (ext in ('.jpg', '.jpeg') and target_ext == '.jpg'):
            parts[name] = compressed
        else:
            stem = name[: -len(ext)]
            new_name = f'{stem}{target_ext}'
            counter = 1
            while new_name in used_names:
                new_name = f'{stem}_{counter}{target_ext}'
                counter += 1
            used_names.discard(name)
            used_names.add(new_name)
            parts.pop(name)
            parts[new_name] = compressed
            names = [new_name if n == name else n for n in names]
            renames[name] = new_name

    if not changed:
        return raw

    if renames:
        for rel_name in list(names):
            if not rel_name.endswith('.rels'):
                continue
            base_dir = posixpath.dirname(posixpath.dirname(rel_name))
            rel_root = ET.fromstring(parts[rel_name])
            rel_changed = False
            for rel in rel_root:
                if rel.get('TargetMode') == 'External':
                    continue
                target = rel.get('Target') or ''
                resolved = target.lstrip('/') if target.startswith('/') else posixpath.normpath(posixpath.join(base_dir, target))
                if resolved in renames:
                    new_target = renames[resolved]
                    rel.set('Target', '/' + new_target if target.startswith('/') else posixpath.relpath(new_target, base_dir))
                    rel_changed = True
            if rel_changed:
                parts[rel_name] = ET.tostring(rel_root, encoding='utf-8', xml_declaration=True)

        ct_path = '[Content_Types].xml'
        if ct_path in parts:
            ct_root = ET.fromstring(parts[ct_path])
            ns_ct = 'http://schemas.openxmlformats.org/package/2006/content-types'
            exts = {
                (node.get('Extension') or '').lower()
                for node in ct_root
                if node.tag.endswith('Default')
            }
            if 'jpg' not in exts:
                ET.SubElement(ct_root, f'{{{ns_ct}}}Default', {'Extension': 'jpg', 'ContentType': 'image/jpeg'})
                parts[ct_path] = ET.tostring(ct_root, encoding='utf-8', xml_declaration=True)

    output = BytesIO()
    with ZipFile(output, 'w', compression=ZIP_DEFLATED) as out_zip:
        for name in names:
            out_zip.writestr(name, parts[name])
    return output.getvalue()


def _bounds_intersects(a, b):
    return a[0] <= b[2] and a[2] >= b[0] and a[1] <= b[3] and a[3] >= b[1]


def _local_name(tag):
    return tag.rsplit('}', 1)[-1]


def normalize_standard_layout(content):
    """Add missing standard motor/listing merges and wrap notes without heavy client JSZip."""
    from .workbook_service import load_document

    raw = bytes(content)
    try:
        workbook = load_document(raw, read_only=True, data_only=True)
    except Exception:
        return raw

    targets_by_title = {}
    try:
        for ws in workbook.worksheets:
            if ws.sheet_state != 'visible':
                continue
            read = lambda r, c, sheet=ws: sheet.cell(r, c).value
            is_motor = all(_normalize_label(read(r, c)) == expected for (r, c), expected in _MOTOR_LABELS.items())
            is_listing = all(_normalize_label(read(r, c)) == expected for (r, c), expected in _LISTING_LABELS.items())
            if not is_motor and not is_listing:
                continue
            if is_motor:
                targets_by_title[ws.title] = (list(_MOTOR_FIELDS), True)
            else:
                listing_ranges = ['C7:E7', 'F7:H7']
                for r_idx, row_vals in enumerate(ws.iter_rows(min_row=8, max_col=2, values_only=True), start=8):
                    b_val = row_vals[1] if len(row_vals) > 1 else None
                    if b_val is not None and re.fullmatch(r'\d+', _normalize_label(b_val)):
                        listing_ranges.extend((f'C{r_idx}:E{r_idx}', f'F{r_idx}:H{r_idx}'))
                targets_by_title[ws.title] = (listing_ranges, False)
    finally:
        workbook.close()

    if not targets_by_title:
        return raw

    with ZipFile(BytesIO(raw)) as archive:
        names = archive.namelist()
        if any(name.startswith('_xmlsignatures/') for name in names):
            return raw
        parts = {name: archive.read(name) for name in names}

    if 'xl/workbook.xml' not in parts or 'xl/_rels/workbook.xml.rels' not in parts:
        return raw

    rel_ns = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
    book_root = ET.fromstring(parts['xl/workbook.xml'])
    rel_map = {
        rel.get('Id'): rel.get('Target', '')
        for rel in ET.fromstring(parts['xl/_rels/workbook.xml.rels'])
    }
    sheet_paths = {}
    for node in book_root.iter():
        if _local_name(node.tag) == 'sheet' and node.get('name') in targets_by_title:
            target = rel_map.get(node.get(rel_ns + 'id'), '')
            if target:
                sheet_paths[node.get('name')] = target.lstrip('/') if target.startswith('/') else posixpath.normpath(posixpath.join('xl', target))

    if not sheet_paths:
        return raw

    shared_strings = []
    if 'xl/sharedStrings.xml' in parts:
        ss_root = ET.fromstring(parts['xl/sharedStrings.xml'])
        for si in ss_root:
            if _local_name(si.tag) != 'si':
                continue
            shared_strings.append(''.join(
                t.text or '' for t in si.iter() if _local_name(t.tag) == 't'
            ))

    changed = False
    wrap_note_cells = []
    for title, part_name in sheet_paths.items():
        if part_name not in parts:
            continue
        root = ET.fromstring(parts[part_name])
        if any(_local_name(child.tag) in ('legacyDrawing', 'tableParts') for child in root):
            continue
        sheet_data = next((child for child in root if _local_name(child.tag) == 'sheetData'), None)
        if sheet_data is None:
            continue
        cell_map = {}
        for row_el in sheet_data:
            if _local_name(row_el.tag) != 'row':
                continue
            for cell_el in row_el:
                if _local_name(cell_el.tag) == 'c' and cell_el.get('r'):
                    cell_map[cell_el.get('r')] = cell_el

        def cell_nonempty(ref):
            cell_el = cell_map.get(ref)
            if cell_el is None:
                return False
            if cell_el.get('cm') or cell_el.get('vm'):
                return True
            t_attr = cell_el.get('t', '')
            if t_attr == 'inlineStr':
                return any(bool(n.text) for n in cell_el.iter() if _local_name(n.tag) == 't')
            for ch in cell_el:
                ln = _local_name(ch.tag)
                if ln == 'f':
                    return True
                if ln == 'v' and ch.text:
                    if t_attr == 's':
                        try:
                            return bool(shared_strings[int(ch.text)])
                        except (ValueError, IndexError):
                            return True
                    return True
            return False

        merge_group = next((child for child in root if _local_name(child.tag) == 'mergeCells'), None)
        existing = {el.get('ref') for el in (merge_group or []) if _local_name(el.tag) == 'mergeCell' and el.get('ref')}
        occupied = [range_boundaries(ref) for ref in existing]
        for hl_group in root:
            if _local_name(hl_group.tag) == 'hyperlinks':
                for hl in hl_group:
                    if hl.get('ref'):
                        occupied.append(range_boundaries(hl.get('ref')))

        ns_uri = root.tag[1:root.tag.index('}')] if root.tag.startswith('{') else 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
        ranges, is_motor = targets_by_title[title]
        sheet_changed = False
        for ref in ranges:
            if ref in existing:
                continue
            area = range_boundaries(ref)
            if any(_bounds_intersects(area, other) for other in occupied):
                continue
            anchor = ref.split(':')[0]
            can_merge = True
            for r_idx in range(area[1], area[3] + 1):
                for c_idx in range(area[0], area[2] + 1):
                    addr = f'{chr(64 + c_idx)}{r_idx}'
                    if addr != anchor and cell_nonempty(addr):
                        can_merge = False
                        break
                if not can_merge:
                    break
            if not can_merge:
                continue
            if merge_group is None:
                merge_group = ET.Element(f'{{{ns_uri}}}mergeCells')
                insert_at = next((idx for idx, el in enumerate(root) if _local_name(el.tag) in _AFTER_MERGES), len(list(root)))
                root.insert(insert_at, merge_group)
            ET.SubElement(merge_group, f'{{{ns_uri}}}mergeCell', {'ref': ref})
            existing.add(ref)
            occupied.append(area)
            if is_motor and ref == 'B65:K72' and 'B65' in cell_map:
                wrap_note_cells.append((part_name, root, cell_map['B65']))
            sheet_changed = True
        if sheet_changed:
            merge_group.set('count', str(len(list(merge_group))))
            parts[part_name] = ET.tostring(root, encoding='utf-8', xml_declaration=True)
            changed = True

    if wrap_note_cells and 'xl/styles.xml' in parts:
        styles_root = ET.fromstring(parts['xl/styles.xml'])
        cell_xfs = next((child for child in styles_root if _local_name(child.tag) == 'cellXfs'), None)
        if cell_xfs is not None:
            from copy import deepcopy
            styles_ns = styles_root.tag[1:styles_root.tag.index('}')] if styles_root.tag.startswith('{') else 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
            wrapped = {}
            modified_sheets = {}
            for part_name, root, b65 in wrap_note_cells:
                try:
                    style_idx = int(b65.get('s') or 0)
                except ValueError:
                    continue
                xfs_children = list(cell_xfs)
                if not 0 <= style_idx < len(xfs_children):
                    continue
                if style_idx not in wrapped:
                    xf_copy = deepcopy(xfs_children[style_idx])
                    align = next((ch for ch in xf_copy if _local_name(ch.tag) == 'alignment'), None)
                    if align is None:
                        align = ET.Element(f'{{{styles_ns}}}alignment')
                        xf_copy.insert(0, align)
                    align.set('wrapText', '1')
                    align.set('vertical', 'top')
                    xf_copy.set('applyAlignment', '1')
                    wrapped[style_idx] = len(list(cell_xfs))
                    cell_xfs.append(xf_copy)
                    cell_xfs.set('count', str(len(list(cell_xfs))))
                b65.set('s', str(wrapped[style_idx]))
                modified_sheets[part_name] = root
            if wrapped:
                parts['xl/styles.xml'] = ET.tostring(styles_root, encoding='utf-8', xml_declaration=True)
                for part_name, root in modified_sheets.items():
                    parts[part_name] = ET.tostring(root, encoding='utf-8', xml_declaration=True)

    if not changed:
        return raw
    output = BytesIO()
    with ZipFile(output, 'w', compression=ZIP_DEFLATED) as out_zip:
        for name in names:
            out_zip.writestr(name, parts[name])
    return output.getvalue()


def _staged_dir():
    root = Path(settings.MEDIA_ROOT) / '_staged_uploads'
    root.mkdir(parents=True, exist_ok=True)
    return root


def _staged_user_key(user):
    return str(getattr(user, 'pk', '') or '')


def _prune_staged_dir(directory):
    now = time.time()
    entries = []
    for meta_path in directory.glob('*.json'):
        try:
            age = now - meta_path.stat().st_mtime
        except OSError:
            continue
        if age > STAGED_MAX_AGE_SECONDS:
            meta_path.unlink(missing_ok=True)
            meta_path.with_suffix('.xlsx').unlink(missing_ok=True)
        else:
            entries.append((meta_path.stat().st_mtime, meta_path))
    if len(entries) > STAGED_MAX_FILES:
        entries.sort(reverse=True)
        for _, stale in entries[STAGED_MAX_FILES:]:
            stale.unlink(missing_ok=True)
            stale.with_suffix('.xlsx').unlink(missing_ok=True)


def save_staged_upload(user, filename, content, source_sheet, sheets):
    directory = _staged_dir()
    _prune_staged_dir(directory)
    staged_id = uuid4().hex
    (directory / f'{staged_id}.xlsx').write_bytes(content)
    (directory / f'{staged_id}.json').write_text(json.dumps({
        'user_key': _staged_user_key(user),
        'name': filename,
        'source_sheet': source_sheet,
        'sheets': list(sheets),
    }, ensure_ascii=False), encoding='utf-8')
    return staged_id


def peek_staged_upload(user, staged_id):
    if not isinstance(staged_id, str) or not re.fullmatch(r'[0-9a-f]{32}', staged_id):
        raise ValidationError('El archivo pre-cargado no es válido. Vuelve a seleccionarlo.')
    directory = _staged_dir()
    meta_path = directory / f'{staged_id}.json'
    data_path = directory / f'{staged_id}.xlsx'
    if not meta_path.is_file() or not data_path.is_file():
        raise ValidationError('El archivo temporal expiró. Vuelve a seleccionar el Excel.')
    meta = json.loads(meta_path.read_text(encoding='utf-8'))
    if meta.get('user_key') != _staged_user_key(user):
        raise ValidationError('El archivo temporal pertenece a otra sesión.')
    return meta['name'], data_path.read_bytes(), meta['source_sheet'], meta['sheets']


def delete_staged_upload(staged_id):
    if not isinstance(staged_id, str) or not re.fullmatch(r'[0-9a-f]{32}', staged_id):
        return
    directory = _staged_dir()
    (directory / f'{staged_id}.json').unlink(missing_ok=True)
    (directory / f'{staged_id}.xlsx').unlink(missing_ok=True)


def csv_workbook(upload):
    if not 0 < upload.size <= settings.PLAN_UPLOAD_MAX_BYTES:
        raise ValidationError('El CSV debe tener contenido y pesar como máximo 20 MB.')
    payload = upload.read()
    try:
        text = payload.decode('utf-16' if payload.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig')
    except UnicodeDecodeError:
        try:
            text = payload.decode('cp1252')
        except UnicodeDecodeError as exc:
            raise ValidationError('Guarde el CSV con codificación UTF-8 y vuelva a importarlo.') from exc
    if not text.strip() or '\x00' in text:
        raise ValidationError('El archivo no es un CSV de texto válido.')
    try:
        delimiter = csv.Sniffer().sniff(text[:8192], delimiters=',;\t').delimiter
    except csv.Error:
        delimiter = ';' if ';' in text.splitlines()[0] and ',' not in text.splitlines()[0] else ','

    name = re.sub(r'[\\/*?:\[\]]', ' ', Path(upload.name).stem).strip(" '")[:31] or 'Datos'
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = name
    rows = 0
    cells = 0
    try:
        for values in csv.reader(StringIO(text, newline=''), delimiter=delimiter, strict=True):
            rows += 1
            cells += max(1, len(values))
            if rows > 1_048_576 or len(values) > 16_384 or cells > MAX_CSV_CELLS:
                raise ValidationError('El CSV supera el límite de 500.000 celdas.')
            if any(len(value) > 32767 for value in values):
                raise ValidationError('Una celda del CSV tiene más de 32.767 caracteres.')
            for column, value in enumerate(values, 1):
                if not value:
                    continue
                cell = sheet.cell(rows, column, value)
                # CSV has no types. Preserve IDs with leading zeroes and treat
                # text that begins with an equals sign as text in the workbook.
                cell.data_type = 's'
        if not rows:
            raise ValidationError('El CSV está vacío.')
    except (csv.Error, ValueError, IllegalCharacterError) as exc:
        raise ValidationError('No se pudo leer el CSV. Revise sus separadores y comillas.') from exc
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def inspect_button_file(upload, selected=None, *, preview=False, allow_default=False, flatten_formulas=True, return_sheets=False):
    from .views import validate_excel
    from .workbook_service import load_document, sanitize_col_level

    suffix = Path(upload.name).suffix.lower()
    if suffix == '.csv':
        content = csv_workbook(upload)
    elif suffix == '.xls':
        from .xls_converter import xls_to_xlsx
        content = xls_to_xlsx(upload)
        if flatten_formulas:
            content = compress_workbook_images(content)
            content = normalize_standard_layout(content)
    else:
        validate_excel(upload)
        content = sanitize_col_level(upload.read())
        if flatten_formulas:
            content = flatten_xlsx_formulas(content)
            content = compress_workbook_images(content)
            content = normalize_standard_layout(content)
    workbook = load_document(content, read_only=True, data_only=True)
    try:
        sheets = [sheet.title for sheet in workbook.worksheets if sheet.sheet_state == 'visible']
        if not sheets:
            raise ValidationError('El archivo debe tener al menos una hoja visible con celdas.')
        if selected and selected not in sheets:
            raise ValidationError('La hoja elegida no está disponible en ese archivo.')
        if not preview:
            if not selected and len(sheets) != 1 and not allow_default:
                raise ValidationError('Elija la hoja que quiere incorporar al proyecto.')
            chosen = selected or sheets[0]
            return (content, chosen, sheets) if return_sheets else (content, chosen)
        selected = selected or sheets[0]
        rows = [
            [str(value)[:120] if value is not None else '' for value in row]
            for row in workbook[selected].iter_rows(max_row=20, max_col=8, values_only=True)
        ]
        return {'sheets': sheets, 'source_sheet': selected, 'rows': rows}
    finally:
        workbook.close()
