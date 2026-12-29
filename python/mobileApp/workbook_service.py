"""Validated, lossless XLSX access for the configurable PDF module."""

from collections import OrderedDict
from contextlib import contextmanager
from copy import copy, deepcopy
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import base64
import colorsys
from fractions import Fraction
from functools import lru_cache
import hashlib
from io import BytesIO
import logging
import math
import posixpath
import re
import threading
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape, quoteattr
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED, ZIP_STORED

from django.core.exceptions import ValidationError
from openpyxl import load_workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font
from openpyxl.styles.colors import COLOR_INDEX
from openpyxl.styles.numbers import is_date_format
from openpyxl.utils.cell import column_index_from_string, get_column_letter
from openpyxl.utils.datetime import from_excel

logger = logging.getLogger(__name__)

MAX_ROWS = 1_048_576
MAX_COLUMNS = 16_384
MAX_WINDOW_ROWS = 100
MAX_WINDOW_COLUMNS = 50


_SINGLE_SHEET_CACHE = OrderedDict()
_SINGLE_SHEET_LOCK = threading.Lock()
_MAX_SINGLE_SHEET_ITEMS = 16
_MAX_SINGLE_SHEET_BYTES = 16 * 1024 * 1024

_SANITIZED_WORKBOOK_CACHE = OrderedDict()
_SANITIZED_WORKBOOK_LOCK = threading.Lock()
_MAX_SANITIZED_ITEMS = 16
_MAX_SANITIZED_BYTES = 24 * 1024 * 1024


def _cache_get(cache, lock, key):
    with lock:
        value = cache.get(key)
        if value is not None:
            cache.move_to_end(key)
        return value


def _cache_put(cache, lock, key, value, size_fn, max_items, max_bytes):
    item_size = size_fn(value)
    if item_size > max_bytes // 2:
        return
    with lock:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > max_items or sum(size_fn(v) for v in cache.values()) > max_bytes:
            if len(cache) <= 1 and item_size <= max_bytes:
                break
            cache.popitem(last=False)


def _content_digest(raw):
    return hashlib.blake2b(raw, digest_size=16).digest()


def sheet_names_and_states(content):
    """Return [(sheet_name, state), ...] in workbook order without full openpyxl parsing."""
    raw = bytes(content)
    ns_s = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
    ns_r = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
    try:
        with ZipFile(BytesIO(raw)) as archive:
            names = archive.namelist()
            by_lower = {name.lower(): name for name in names}
            wb_member = by_lower.get('xl/workbook.xml')
            if not wb_member:
                raise KeyError('xl/workbook.xml')
            wb_root = ET.fromstring(archive.read(wb_member))
            sheets_el = wb_root.find(ns_s + 'sheets')
            if sheets_el is None:
                return []
            chartsheet_rids = set()
            valid_rids = set()
            rels_parsed = False
            rels_member = by_lower.get('xl/_rels/workbook.xml.rels')
            if rels_member:
                try:
                    for rel in ET.fromstring(archive.read(rels_member)):
                        rid = rel.get('Id', '')
                        rel_type = rel.get('Type', '')
                        if rel_type.endswith('/chartsheet') and rid:
                            chartsheet_rids.add(rid)
                        elif rel.get('TargetMode') != 'External':
                            target_member = _resolve_zip_member(wb_member, rel.get('Target', ''), by_lower)
                            if target_member and rid:
                                valid_rids.add(rid)
                    rels_parsed = True
                except ET.ParseError:
                    rels_parsed = False
            all_entries = []
            filtered_entries = []
            for item in sheets_el:
                name = item.get('name') or ''
                if not name:
                    continue
                state = item.get('state') or 'visible'
                rid = item.get(ns_r + 'id') or ''
                all_entries.append((name, state))
                if rels_parsed and (rid in chartsheet_rids or (valid_rids and rid and rid not in valid_rids)):
                    continue
                filtered_entries.append((name, state))
            entries = filtered_entries or all_entries
            if entries:
                return entries
    except (BadZipFile, KeyError, ET.ParseError, OSError):
        pass
    workbook = load_document(raw, read_only=True)
    try:
        return [(ws.title, getattr(ws, 'sheet_state', None) or 'visible') for ws in workbook.worksheets]
    finally:
        workbook.close()


def extract_single_sheet_zip(content, sheet_name):
    """Extract an in-memory single-sheet XLSX package using ZIP_STORED for fast loading."""
    raw = bytes(content)
    digest = _content_digest(raw)
    cache_key = (digest, sheet_name)
    cached = _cache_get(_SINGLE_SHEET_CACHE, _SINGLE_SHEET_LOCK, cache_key)
    if cached is not None:
        return cached

    from .xlsx_package import xml as package_xml
    ns_s = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
    ns_r = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
    try:
        with ZipFile(BytesIO(raw)) as archive:
            names = archive.namelist()
            by_lower = {name.lower(): name for name in names}
            wb_member = by_lower.get('xl/workbook.xml')
            if not wb_member:
                return raw
            raw_wb = archive.read(wb_member)
            wb_root = ET.fromstring(raw_wb)
            sheets_el = wb_root.find(ns_s + 'sheets')
            if sheets_el is None:
                return None
            sheet_nodes = list(sheets_el)
            matches = [(idx, item) for idx, item in enumerate(sheet_nodes) if item.get('name') == sheet_name]
            if not matches:
                return None
            if len(sheet_nodes) <= 1 and matches[0][1].get('state', 'visible') == 'visible':
                _cache_put(_SINGLE_SHEET_CACHE, _SINGLE_SHEET_LOCK, cache_key, raw,
                           len, _MAX_SINGLE_SHEET_ITEMS, _MAX_SINGLE_SHEET_BYTES)
                return raw

            original_index, selected = matches[0]
            relationship_id = selected.get(ns_r + 'id')
            for item in sheet_nodes:
                if item is not selected:
                    sheets_el.remove(item)
            selected.set('state', 'visible')
            for container_tag in (ns_s + 'pivotCaches', ns_s + 'externalReferences'):
                node = wb_root.find(container_tag)
                if node is not None:
                    wb_root.remove(node)
            for view in wb_root.findall('.//' + ns_s + 'workbookView'):
                view.set('activeTab', '0')
                view.set('firstSheet', '0')
            definitions = wb_root.find(ns_s + 'definedNames')
            if definitions is not None:
                for item in list(definitions):
                    local_id = item.get('localSheetId')
                    if local_id is not None:
                        if local_id != str(original_index):
                            definitions.remove(item)
                        else:
                            item.set('localSheetId', '0')
                    elif '!' in (item.text or '') and sheet_name + '!' not in item.text and "'" + sheet_name + "'!" not in item.text:
                        definitions.remove(item)

            replacements = {wb_member: package_xml(wb_root, raw_wb)}
            rels_member = by_lower.get('xl/_rels/workbook.xml.rels')
            if rels_member:
                relations = ET.fromstring(archive.read(rels_member))
                for item in list(relations):
                    rel_type = item.get('Type', '')
                    if rel_type.endswith(('/calcChain', '/externalLink', '/pivotCacheDefinition', '/chartsheet')) or (
                        rel_type.endswith('/worksheet') and item.get('Id') != relationship_id
                    ):
                        relations.remove(item)
                        continue
                    if item.get('TargetMode') == 'External':
                        continue
                    resolved = _resolve_zip_member(wb_member, item.get('Target', ''), by_lower)
                    if resolved:
                        item.set('Target', posixpath.relpath(resolved, posixpath.dirname(wb_member)))
                replacements[rels_member] = package_xml(relations)

            keep = set()
            pending = ['']
            dropped_meta = {'docprops/core.xml', 'docprops/custom.xml'}
            while pending:
                part = pending.pop()
                if part:
                    if part.lower() in dropped_meta or part in keep:
                        continue
                    keep.add(part)
                rel_name = (
                    posixpath.join(posixpath.dirname(part), '_rels', posixpath.basename(part) + '.rels')
                    if part else '_rels/.rels'
                )
                rel_part = by_lower.get(rel_name.lower())
                if not rel_part:
                    continue
                keep.add(rel_part)
                rel_bytes = replacements.get(rel_part, archive.read(rel_part))
                try:
                    rel_root = ET.fromstring(rel_bytes)
                except ET.ParseError:
                    continue
                for relation in rel_root:
                    if relation.get('TargetMode') == 'External':
                        continue
                    matched = _resolve_zip_member(part, relation.get('Target', ''), by_lower)
                    if matched and matched.lower() not in dropped_meta:
                        pending.append(matched)

            ct_member = by_lower.get('[content_types].xml')
            if ct_member:
                keep.add(ct_member)
                keep_lower = {item.lower() for item in keep}
                ct_root = ET.fromstring(archive.read(ct_member))
                for item in list(ct_root):
                    if item.tag.endswith('Override') and (item.get('PartName') or '').lstrip('/').lower() not in keep_lower:
                        ct_root.remove(item)
                replacements[ct_member] = package_xml(ct_root)

            output = BytesIO()
            with ZipFile(output, 'w', compression=ZIP_STORED) as out_zip:
                for member in names:
                    if member in keep:
                        out_zip.writestr(member, replacements.get(member) or archive.read(member))
            result = output.getvalue()
            _cache_put(_SINGLE_SHEET_CACHE, _SINGLE_SHEET_LOCK, cache_key, result,
                       len, _MAX_SINGLE_SHEET_ITEMS, _MAX_SINGLE_SHEET_BYTES)
            return result
    except (BadZipFile, KeyError, ET.ParseError, OSError):
        return raw


def positive_integer(value, name, maximum=None):
    if type(value) is not int or value < 1 or (maximum is not None and value > maximum):
        raise ValidationError(f'{name} debe ser un entero válido mayor que cero.')
    return value


_COL_TAG_RE = re.compile(rb'<(?:[A-Za-z_][\w.-]*:)?(?:col|row)\b[^>]*>')
_COL_LEVEL_ATTR_RE = re.compile(rb'\s+level=(?:"([^"]*)"|\'([^\']*)\')')
_ALLOWED_COL_ATTRS = {'min', 'max', 'width', 'bestFit', 'hidden', 'outlineLevel', 'collapsed', 'style', 'customWidth'}
_DROP_ALWAYS_REL_SUFFIXES = (
    '/calcChain', '/externalLink', '/pivotCacheDefinition', '/pivotTable',
    '/chartsheet', '/comments', '/threadedComments',
)
_DROP_EXTRAS_REL_SUFFIXES = ('/drawing', '/table', '/vmlDrawing', '/chart', '/image')
_DROP_WORKSHEET_EXTRAS = {
    'drawing', 'legacyDrawing', 'legacyDrawingHF', 'autoFilter', 'dataValidations',
    'conditionalFormatting', 'tableParts', 'hyperlinks', 'pageSetup', 'pageMargins',
    'printOptions', 'headerFooter', 'scenarios', 'extLst', 'controls', 'oleObjects',
    'customProperties', 'ignoredErrors', 'protectedRanges', 'sheetViews', 'sheetPr',
}


def _clean_tag_level(match):
    tag = match.group(0)
    if b'level=' not in tag:
        return tag
    level_match = _COL_LEVEL_ATTR_RE.search(tag)
    level_value = (level_match.group(1) if level_match.group(1) is not None else level_match.group(2)) if level_match else b''
    cleaned = _COL_LEVEL_ATTR_RE.sub(b'', tag)
    if b'outlineLevel=' not in cleaned and level_value.isdigit():
        suffix = b'/>' if cleaned.endswith(b'/>') else b'>'
        cleaned = cleaned[:-len(suffix)] + b' outlineLevel="' + level_value + b'"' + suffix
    return cleaned


def sanitize_col_level(content):
    """Strip non-standard `level` attributes emitted by SheetJS on <col>/<row> elements."""
    raw = bytes(content)
    changed = False
    with ZipFile(BytesIO(raw)) as archive:
        names = archive.namelist()
        parts = {}
        for name in names:
            data = archive.read(name)
            lower = name.lower()
            if lower.startswith('xl/worksheets/') and lower.endswith('.xml') and b'level=' in data:
                cleaned = _COL_TAG_RE.sub(_clean_tag_level, data)
                if cleaned != data:
                    changed = True
                    data = cleaned
            parts[name] = data
    if not changed:
        return raw
    output = BytesIO()
    with ZipFile(output, 'w', compression=ZIP_DEFLATED) as archive:
        for name in names:
            archive.writestr(name, parts[name])
    return output.getvalue()


def _resolve_zip_member(base_part, target, by_lower):
    normalized = (target or '').replace('\\', '/')
    if not normalized:
        return None
    if normalized.startswith('/'):
        candidate = normalized.lstrip('/')
    else:
        base_dir = posixpath.dirname(base_part)
        candidate = posixpath.normpath(posixpath.join(base_dir, normalized)) if base_dir else posixpath.normpath(normalized)
    return by_lower.get(candidate.lower())


def _int_in_range(value, minimum, maximum=None):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if parsed < minimum or (maximum is not None and parsed > maximum):
        return None
    return parsed


def _finite_number(value, minimum=0.0):
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) and parsed >= minimum else None


def _clean_styles_xml(styles_bytes):
    try:
        root = ET.fromstring(styles_bytes)
    except ET.ParseError:
        return None, 0, 0
    for font in root.iter():
        if font.tag.split('}')[-1] != 'font':
            continue
        for child in list(font):
            if child.tag.split('}')[-1] == 'family':
                if _int_in_range(child.get('val'), 0, 14) is None:
                    font.remove(child)
    for border in root.iter():
        if border.tag.split('}')[-1] == 'border':
            for edge in border:
                if edge.get('style') in ('', 'none'):
                    edge.attrib.pop('style', None)
    for align in root.iter():
        if align.tag.split('}')[-1] == 'alignment' and 'textRotation' in align.attrib:
            rot = _int_in_range(align.get('textRotation'), 0, 255)
            if rot is None or (rot > 180 and rot != 255):
                align.attrib.pop('textRotation', None)
    cell_xf_count = sum(
        len(el) for el in root if el.tag.split('}')[-1] == 'cellXfs'
    )
    dxf_count = sum(
        len(el) for el in root if el.tag.split('}')[-1] == 'dxfs'
    )
    return ET.tostring(root, encoding='utf-8', xml_declaration=True), cell_xf_count, dxf_count


def _clean_rels_xml(rels_bytes, owner_part, by_lower, dropped_lower, *, strip_extras):
    try:
        root = ET.fromstring(rels_bytes)
    except ET.ParseError:
        return None, set(), set(), set()
    kept_rids = set()
    dropped_rids = set()
    chartsheet_rids = set()
    blocked_suffixes = _DROP_ALWAYS_REL_SUFFIXES + (_DROP_EXTRAS_REL_SUFFIXES if strip_extras else ())
    for rel in list(root):
        rid = rel.get('Id', '')
        rel_type = rel.get('Type', '')
        if any(rel_type.endswith(suffix) for suffix in blocked_suffixes):
            if rel_type.endswith('/chartsheet') and rid:
                chartsheet_rids.add(rid)
            if rid:
                dropped_rids.add(rid)
            root.remove(rel)
            continue
        if rel.get('TargetMode') == 'External':
            if rid:
                kept_rids.add(rid)
            continue
        member = _resolve_zip_member(owner_part, rel.get('Target', ''), by_lower)
        if not member or member.lower() in dropped_lower:
            if rid:
                dropped_rids.add(rid)
            root.remove(rel)
            continue
        owner_dir = posixpath.dirname(owner_part)
        rel.set('Target', posixpath.relpath(member, owner_dir) if owner_dir else member)
        if rid:
            kept_rids.add(rid)
    return ET.tostring(root, encoding='utf-8', xml_declaration=True), kept_rids, dropped_rids, chartsheet_rids


def _clean_worksheet_xml(ws_bytes, kept_rids, cell_xf_count, dxf_count, shared_count, *, strip_extras, strip_styles):
    try:
        root = ET.fromstring(ws_bytes)
    except ET.ParseError:
        return ws_bytes
    for child in list(root):
        local = child.tag.split('}')[-1]
        if strip_extras and local in _DROP_WORKSHEET_EXTRAS:
            root.remove(child)
            continue
        if local == 'cols':
            for col in list(child):
                if col.tag.split('}')[-1] != 'col':
                    continue
                if 'level' in col.attrib and 'outlineLevel' not in col.attrib:
                    lvl = _int_in_range(col.get('level'), 0, 7)
                    if lvl is not None:
                        col.set('outlineLevel', str(lvl))
                for attr in list(col.attrib):
                    if attr not in _ALLOWED_COL_ATTRS:
                        col.attrib.pop(attr, None)
                if _int_in_range(col.get('min'), 1, MAX_COLUMNS) is None:
                    child.remove(col)
                    continue
                if 'max' in col.attrib and _int_in_range(col.get('max'), 1, MAX_COLUMNS) is None:
                    child.remove(col)
                    continue
                if 'width' in col.attrib and _finite_number(col.get('width'), 0.0) is None:
                    col.attrib.pop('width', None)
                if 'outlineLevel' in col.attrib and _int_in_range(col.get('outlineLevel'), 0) is None:
                    col.attrib.pop('outlineLevel', None)
                if 'style' in col.attrib and (strip_styles or _int_in_range(col.get('style'), 0, max(cell_xf_count - 1, -1)) is None):
                    col.attrib.pop('style', None)
            if not len(child):
                root.remove(child)
        elif local == 'sheetViews':
            for sv in child:
                if sv.tag.split('}')[-1] == 'sheetView' and 'zoomScale' in sv.attrib:
                    if _int_in_range(sv.get('zoomScale'), 10, 400) is None:
                        sv.attrib.pop('zoomScale', None)
        elif local == 'conditionalFormatting':
            for rule in list(child):
                if rule.tag.split('}')[-1] == 'cfRule' and 'dxfId' in rule.attrib:
                    if strip_styles or _int_in_range(rule.get('dxfId'), 0, max(dxf_count - 1, -1)) is None:
                        child.remove(rule)
            if not len(child):
                root.remove(child)
        elif local == 'mergeCells':
            for mc in list(child):
                ref = mc.get('ref', '')
                if not re.fullmatch(r'[A-Za-z]{1,3}\d+:[A-Za-z]{1,3}\d+', ref):
                    child.remove(mc)
            if len(child):
                child.set('count', str(len(child)))
            else:
                root.remove(child)
        elif local in ('hyperlinks', 'tableParts'):
            for item in list(child):
                rid = next((v for k, v in item.attrib.items() if k.split('}')[-1] == 'id'), None)
                if rid and rid not in kept_rids:
                    child.remove(item)
            if not len(child):
                root.remove(child)
            elif local == 'tableParts':
                child.set('count', str(len(child)))
        elif local == 'drawing':
            rid = next((v for k, v in child.attrib.items() if k.split('}')[-1] == 'id'), None)
            if rid and rid not in kept_rids:
                root.remove(child)
        elif local == 'sheetData':
            for row in child:
                if row.tag.split('}')[-1] != 'row':
                    continue
                if 'level' in row.attrib and 'outlineLevel' not in row.attrib:
                    lvl = _int_in_range(row.get('level'), 0, 7)
                    if lvl is not None:
                        row.set('outlineLevel', str(lvl))
                row.attrib.pop('level', None)
                if 'ht' in row.attrib and _finite_number(row.get('ht'), 0.0) is None:
                    row.attrib.pop('ht', None)
                if 'outlineLevel' in row.attrib and _int_in_range(row.get('outlineLevel'), 0) is None:
                    row.attrib.pop('outlineLevel', None)
                if 's' in row.attrib and (strip_styles or _int_in_range(row.get('s'), 0, max(cell_xf_count - 1, -1)) is None):
                    row.attrib.pop('s', None)
                for cell in row:
                    if cell.tag.split('}')[-1] != 'c':
                        continue
                    if 's' in cell.attrib and (strip_styles or _int_in_range(cell.get('s'), 0, max(cell_xf_count - 1, -1)) is None):
                        cell.attrib.pop('s', None)
                    if cell.get('t') == 's':
                        v_node = next((el for el in cell if el.tag.split('}')[-1] == 'v'), None)
                        idx = _int_in_range(v_node.text if v_node is not None else None, 0, max(shared_count - 1, -1))
                        if idx is None:
                            cell.attrib.pop('t', None)
                            if v_node is not None:
                                cell.remove(v_node)
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)


def _sanitize_for_openpyxl(raw, *, strip_extras=False, strip_styles=False):
    """Build a sanitized in-memory XLSX copy when openpyxl rejects quirkier OOXML parts."""
    with ZipFile(BytesIO(raw)) as archive:
        names = archive.namelist()
        by_lower = {name.lower(): name for name in names}
        if 'xl/workbook.xml' not in by_lower:
            return raw
        parts = {name: archive.read(name) for name in names}

    dropped_lower = {'docprops/core.xml', 'docprops/custom.xml', 'xl/calcchain.xml'}
    if strip_styles:
        dropped_lower.add('xl/styles.xml')

    cell_xf_count = dxf_count = 0
    styles_member = by_lower.get('xl/styles.xml')
    if styles_member and not strip_styles:
        cleaned_styles, cell_xf_count, dxf_count = _clean_styles_xml(parts[styles_member])
        if cleaned_styles is None:
            dropped_lower.add('xl/styles.xml')
            strip_styles = True
        else:
            parts[styles_member] = cleaned_styles

    shared_count = 0
    shared_member = by_lower.get('xl/sharedstrings.xml')
    if shared_member:
        try:
            shared_root = ET.fromstring(parts[shared_member])
            shared_count = len(shared_root)
        except ET.ParseError:
            dropped_lower.add('xl/sharedstrings.xml')

    rels_kept = {}
    chartsheet_rids = set()
    wb_kept_rids = set()
    wb_rels_member = by_lower.get('xl/_rels/workbook.xml.rels')
    if wb_rels_member:
        cleaned_wb_rels, wb_kept_rids, _, chartsheet_rids = _clean_rels_xml(
            parts[wb_rels_member], by_lower['xl/workbook.xml'], by_lower, dropped_lower, strip_extras=strip_extras,
        )
        if cleaned_wb_rels is not None:
            parts[wb_rels_member] = cleaned_wb_rels

    root_rels_member = by_lower.get('_rels/.rels')
    if root_rels_member:
        cleaned_root_rels, _, _, _ = _clean_rels_xml(
            parts[root_rels_member], '', by_lower, dropped_lower, strip_extras=strip_extras,
        )
        if cleaned_root_rels is not None:
            parts[root_rels_member] = cleaned_root_rels

    wb_member = by_lower['xl/workbook.xml']
    try:
        wb_root = ET.fromstring(parts[wb_member])
        for child in list(wb_root):
            local = child.tag.split('}')[-1]
            if local in ('externalReferences', 'pivotCaches') or (strip_extras and local == 'definedNames'):
                wb_root.remove(child)
            elif local == 'sheets' and (chartsheet_rids or wb_kept_rids):
                kept_sheets = [
                    sheet for sheet in child
                    if (rid := next((v for k, v in sheet.attrib.items() if k.split('}')[-1] == 'id'), None)) not in chartsheet_rids
                    and (not wb_kept_rids or not rid or rid in wb_kept_rids)
                ]
                if kept_sheets and len(kept_sheets) < len(child):
                    child[:] = kept_sheets
        parts[wb_member] = ET.tostring(wb_root, encoding='utf-8', xml_declaration=True)
    except ET.ParseError:
        pass

    for name in list(names):
        lower = name.lower()
        if lower.startswith('xl/worksheets/') and lower.endswith('.xml'):
            rels_name = posixpath.join(posixpath.dirname(name), '_rels', posixpath.basename(name) + '.rels')
            rels_member = by_lower.get(rels_name.lower())
            ws_kept = set()
            if rels_member:
                cleaned_ws_rels, ws_kept, _, _ = _clean_rels_xml(
                    parts[rels_member], name, by_lower, dropped_lower, strip_extras=strip_extras,
                )
                if cleaned_ws_rels is not None:
                    parts[rels_member] = cleaned_ws_rels
                    rels_kept[name] = ws_kept
            parts[name] = _clean_worksheet_xml(
                parts[name], ws_kept, cell_xf_count, dxf_count, shared_count,
                strip_extras=strip_extras, strip_styles=strip_styles,
            )

    ct_member = by_lower.get('[content_types].xml')
    if ct_member:
        try:
            ct_root = ET.fromstring(parts[ct_member])
            for item in list(ct_root):
                part_name = (item.get('PartName') or '').lstrip('/').lower()
                if part_name in dropped_lower:
                    ct_root.remove(item)
            parts[ct_member] = ET.tostring(ct_root, encoding='utf-8', xml_declaration=True)
        except ET.ParseError:
            pass

    output = BytesIO()
    with ZipFile(output, 'w', compression=ZIP_STORED) as target:
        for name in names:
            if name.lower() in dropped_lower:
                continue
            target.writestr(name, parts[name])
    return output.getvalue()


def load_document(content, *, read_only=True, data_only=False):
    raw = bytes(content)
    digest = _content_digest(raw)
    cached = _cache_get(_SANITIZED_WORKBOOK_CACHE, _SANITIZED_WORKBOOK_LOCK, digest)
    if cached is not None:
        candidate, _ = cached
        try:
            workbook = load_workbook(BytesIO(candidate), read_only=read_only, data_only=data_only, keep_links=False)
            if workbook.sheetnames:
                return workbook
            workbook.close()
        except Exception:
            pass
    try:
        workbook = load_workbook(BytesIO(raw), read_only=read_only, data_only=data_only, keep_links=False)
        if workbook.sheetnames:
            return workbook
        workbook.close()
        raise ValueError('Workbook loaded without sheets')
    except BadZipFile as exc:
        raise ValidationError('No se pudo leer el libro Excel guardado.') from exc
    except Exception as exc:
        for stage, options in (
            ('sanitized', {}),
            ('strip_extras', {'strip_extras': True}),
            ('strip_styles', {'strip_extras': True, 'strip_styles': True}),
        ):
            try:
                candidate = _sanitize_for_openpyxl(raw, **options)
                workbook = load_workbook(BytesIO(candidate), read_only=read_only, data_only=data_only, keep_links=False)
                if not workbook.sheetnames:
                    workbook.close()
                    continue
                _cache_put(_SANITIZED_WORKBOOK_CACHE, _SANITIZED_WORKBOOK_LOCK, digest,
                           (candidate, stage), lambda item: len(item[0]),
                           _MAX_SANITIZED_ITEMS, _MAX_SANITIZED_BYTES)
                logger.warning('Recovered workbook during load_document (%s fallback; initial=%s)', stage, type(exc).__name__)
                return workbook
            except Exception:
                continue
        logger.warning('Failed to read saved Excel workbook (%s: %s)', type(exc).__name__, exc)
        raise ValidationError('No se pudo leer el libro Excel guardado.') from exc


def sheet_dimensions(sheet):
    rows = max(sheet.max_row or 1, max(sheet.row_dimensions, default=1) if hasattr(sheet, 'row_dimensions') else 1)
    max_col = sheet.max_column or 1
    columns = max_col
    if hasattr(sheet, 'column_dimensions'):
        from openpyxl.utils.cell import column_index_from_string
        for key, dimension in sheet.column_dimensions.items():
            col_min = dimension.min or column_index_from_string(key)
            col_max = dimension.max or col_min
            # Ignore huge open-ended style spans (e.g. min=12 max=256/16384) with no data past max_col.
            if col_max > max_col and (col_max - col_min >= 50 or col_max >= max(max_col + 50, 200)):
                continue
            columns = max(columns, col_max)
    return {'name': sheet.title, 'rows': min(rows, MAX_ROWS), 'columns': min(columns, MAX_COLUMNS)}


_CACHE_LOCK = threading.Lock()
_WORKBOOK_CACHE = OrderedDict()
_WORKBOOK_CACHE_MAX = 2
_WORKBOOK_CACHE_LIMIT = 25 * 1024 * 1024
_SHEETS_META_CACHE = OrderedDict()
_SHEETS_META_CACHE_MAX = 8


@contextmanager
def _cached_workbook(raw, *, data_only=False):
    if len(raw) > _WORKBOOK_CACHE_LIMIT:
        workbook = load_document(raw, read_only=False, data_only=data_only)
        try:
            yield workbook
        finally:
            workbook.close()
        return
    key = (len(raw), hashlib.sha256(raw).hexdigest(), data_only)
    evicted = None
    with _CACHE_LOCK:
        entry = _WORKBOOK_CACHE.get(key)
        if entry is not None:
            _WORKBOOK_CACHE.move_to_end(key)
    if entry is None:
        fresh = load_document(raw, read_only=False, data_only=data_only)
        with _CACHE_LOCK:
            entry = _WORKBOOK_CACHE.get(key)
            if entry is not None:
                _WORKBOOK_CACHE.move_to_end(key)
                fresh.close()
            else:
                entry = (threading.Lock(), fresh)
                _WORKBOOK_CACHE[key] = entry
                if len(_WORKBOOK_CACHE) > _WORKBOOK_CACHE_MAX:
                    _, evicted = _WORKBOOK_CACHE.popitem(last=False)
    if evicted is not None:
        evict_lock, evict_wb = evicted
        with evict_lock:
            evict_wb.close()
    entry_lock, workbook = entry
    with entry_lock:
        yield workbook


def document_sheets(content):
    raw = bytes(content)
    if len(raw) <= _WORKBOOK_CACHE_LIMIT:
        meta_key = (len(raw), hashlib.sha256(raw).hexdigest())
        with _CACHE_LOCK:
            cached = _SHEETS_META_CACHE.get(meta_key)
            if cached is not None:
                _SHEETS_META_CACHE.move_to_end(meta_key)
                return deepcopy(cached)
    with _cached_workbook(raw, data_only=False) as workbook:
        sheets = [sheet_metadata(sheet, workbook) for sheet in workbook.worksheets]
        from .workbook_charts import add_chart_layouts
        add_chart_layouts(raw, workbook, sheets)
    if len(raw) <= _WORKBOOK_CACHE_LIMIT:
        with _CACHE_LOCK:
            _SHEETS_META_CACHE[meta_key] = deepcopy(sheets)
            if len(_SHEETS_META_CACHE) > _SHEETS_META_CACHE_MAX:
                _SHEETS_META_CACHE.popitem(last=False)
    return sheets


def _theme_colors(workbook):
    if hasattr(workbook, '_mobile_theme_colors'):
        return workbook._mobile_theme_colors
    if not workbook.loaded_theme:
        return []
    try:
        root = ET.fromstring(workbook.loaded_theme)
        scheme = root.find('.//{http://schemas.openxmlformats.org/drawingml/2006/main}clrScheme')
        colors = {entry.tag.rsplit('}', 1)[-1]: next(iter(entry)).get('lastClr') or next(iter(entry)).get('val') for entry in scheme}
        # Spreadsheet theme indices differ from clrScheme element order.
        workbook._mobile_theme_colors = [colors.get(name) for name in ('lt1', 'dk1', 'lt2', 'dk2', 'accent1', 'accent2', 'accent3', 'accent4', 'accent5', 'accent6', 'hlink', 'folHlink')]
        return workbook._mobile_theme_colors
    except (ET.ParseError, AttributeError, TypeError, StopIteration):
        return []


def _color(color, workbook, fallback=None):
    if color is None:
        return fallback
    value = None
    if color.type == 'rgb':
        value = color.rgb[-6:]
    elif color.type == 'indexed' and 0 <= color.indexed < len(COLOR_INDEX):
        palette = workbook._colors or COLOR_INDEX
        value = palette[color.indexed][-6:] if color.indexed < len(palette) else COLOR_INDEX[color.indexed][-6:]
    elif color.type == 'theme':
        theme = _theme_colors(workbook)
        if 0 <= color.theme < len(theme):
            value = theme[color.theme]
    if not value or not re.fullmatch(r'[0-9a-fA-F]{6}', value):
        return fallback
    if color.tint:
        red, green, blue = [int(value[index:index + 2], 16) / 255 for index in (0, 2, 4)]
        hue, light, saturation = colorsys.rgb_to_hls(red, green, blue)
        light = light * (1 + color.tint) if color.tint < 0 else light * (1 - color.tint) + color.tint
        value = ''.join(f'{round(channel * 255):02x}' for channel in colorsys.hls_to_rgb(hue, light, saturation))
    return '#' + value


def _font_style(font, workbook):
    result = {}
    if font.name:
        result['fontFamily'] = font.name
    if font.sz:
        result['fontSize'] = f'{font.sz * 96 / 72:g}px'
    if font.bold:
        result['fontWeight'] = 'bold'
    if font.italic:
        result['fontStyle'] = 'italic'
    decorations = []
    if font.underline:
        decorations.append('underline')
    if font.strike:
        decorations.append('line-through')
    if decorations:
        result['textDecoration'] = ' '.join(decorations)
    color = _color(font.color, workbook)
    if color:
        result['color'] = color
    return result


_BORDER_STYLES = {
    'hair': ('1px', 'solid'), 'thin': ('1px', 'solid'), 'medium': ('2px', 'solid'),
    'thick': ('3px', 'solid'), 'double': ('3px', 'double'), 'dotted': ('1px', 'dotted'),
    'dashed': ('1px', 'dashed'), 'dashDot': ('1px', 'dashed'),
    'dashDotDot': ('1px', 'dashed'), 'mediumDashed': ('2px', 'dashed'),
    'mediumDashDot': ('2px', 'dashed'), 'mediumDashDotDot': ('2px', 'dashed'),
    'slantDashDot': ('2px', 'dashed'),
}


def _border_css(edge, workbook):
    if not edge or not edge.style:
        return None
    width, style = _BORDER_STYLES.get(edge.style, ('1px', 'solid'))
    return f'{width} {style} {_color(edge.color, workbook, "#000000")}'


def _merged_outer_borders(sheet, workbook, merge, style_dict):
    """Resolve the 4 outer borders of a merged range from its perimeter cells."""
    r1, r2, c1, c2 = merge.min_row, merge.max_row, merge.min_col, merge.max_col

    def find_edge(coords, side):
        for coord in coords:
            cell = sheet._cells.get(coord)
            if cell is not None and cell.has_style and cell.border:
                css = _border_css(getattr(cell.border, side, None), workbook)
                if css:
                    return css
        return None

    edges = {
        'Top': find_edge([(r1, c) for c in range(c1, c2 + 1)], 'top'),
        'Bottom': find_edge([(r2, c) for c in range(c1, c2 + 1)] + [(r1, c1)], 'bottom'),
        'Left': find_edge([(r, c1) for r in range(r1, r2 + 1)], 'left'),
        'Right': find_edge([(r, c2) for r in range(r1, r2 + 1)] + [(r1, c1)], 'right'),
    }
    for side, css in edges.items():
        if css:
            style_dict['border' + side] = css
    return style_dict


def cell_style(cell, workbook):
    result = _font_style(cell.font, workbook)
    if cell.fill.patternType == 'solid':
        color = _color(cell.fill.fgColor, workbook)
        if color:
            result['backgroundColor'] = color
    alignment = cell.alignment
    if alignment.horizontal in ('left', 'center', 'right', 'justify'):
        result['textAlign'] = alignment.horizontal
    elif alignment.horizontal in ('centerContinuous', 'distributed'):
        result['textAlign'] = 'center'
    if alignment.vertical:
        result['verticalAlign'] = {'center': 'middle', 'distributed': 'middle', 'justify': 'middle'}.get(alignment.vertical, alignment.vertical)
    if alignment.wrap_text:
        result.update(whiteSpace='pre-wrap', overflowWrap='break-word')
    else:
        result['whiteSpace'] = 'pre'
    if alignment.indent:
        result['textIndent'] = f'{alignment.indent * 3}ch'
    if alignment.shrink_to_fit:
        result['shrinkToFit'] = True
    if alignment.textRotation:
        result['textRotation'] = alignment.textRotation
    for side in ('top', 'right', 'bottom', 'left'):
        css = _border_css(getattr(cell.border, side), workbook)
        if css:
            result['border' + side.title()] = css
    return result


@lru_cache(maxsize=64)
def _digit_width(name, size, bold=False, italic=False):
    """Measure the workbook's Normal font, rather than assuming Calibri 11."""
    from PIL import ImageFont
    families = {'arial': 'arial', 'calibri': 'calibri', 'times new roman': 'times', 'courier new': 'cour', 'tahoma': 'tahoma', 'verdana': 'verdana'}
    filename = families.get((name or '').casefold(), (name or 'calibri').replace(' ', ''))
    suffix = 'bi' if bold and italic else 'bd' if bold else 'i' if italic else ''
    try:
        font = ImageFont.truetype(filename + suffix + '.ttf', max(1, round(size * 96 / 72)))
        return max(1, round(max(font.getlength(digit) for digit in '0123456789')))
    except OSError:
        return max(1, round(7 * size / (10 if filename == 'arial' else 11)))


def _column_pixels(width, digit_width=7):
    # ISO/IEC 29500 col@width already includes the five-pixel padding. Adding
    # it again shifts every section and each anchored drawing in a form.
    # https://learn.microsoft.com/en-us/dotnet/api/documentformat.openxml.spreadsheet.column
    return max(1, int(((256 * width + int(128 / digit_width)) / 256) * digit_width))


def sheet_metadata(sheet, workbook):
    metadata = sheet_dimensions(sheet)
    normal = workbook._fonts[0] if workbook._fonts else Font()
    digit_width = _digit_width(normal.name, normal.sz or 11, normal.bold, normal.italic)
    raw_default_row = getattr(sheet.sheet_format, 'defaultRowHeight', None)
    default_row = (raw_default_row if isinstance(raw_default_row, (int, float)) and math.isfinite(raw_default_row) and raw_default_row > 0 else 15) * 96 / 72
    # With no explicit defaultColWidth, 8.43 is the UI character count, not
    # col@width. It needs padding once (explicit XML widths already have it).
    default_width = getattr(sheet.sheet_format, 'defaultColWidth', None)
    if not isinstance(default_width, (int, float)) or not math.isfinite(default_width) or default_width <= 0:
        default_width = None
    default_col = _column_pixels(default_width if default_width is not None else 8.43 + 5 / digit_width, digit_width)
    row_heights = {
        str(index): dimension.height * 96 / 72
        for index, dimension in sheet.row_dimensions.items()
        if isinstance(dimension.height, (int, float)) and math.isfinite(dimension.height) and dimension.height > 0
    }
    column_widths = {}
    hidden_columns = []
    for key, dimension in sheet.column_dimensions.items():
        try:
            first = dimension.min or column_index_from_string(key)
        except ValueError:
            continue
        last = dimension.max or first
        for index in range(first, min(last, MAX_COLUMNS) + 1):
            if isinstance(dimension.width, (int, float)) and math.isfinite(dimension.width) and dimension.width > 0:
                column_widths[str(index)] = _column_pixels(dimension.width, digit_width)
            if dimension.hidden:
                hidden_columns.append(index)
    hidden_rows = [index for index, dimension in sheet.row_dimensions.items() if dimension.hidden]
    merges = [dict(min_row=merged.min_row, max_row=merged.max_row, min_col=merged.min_col, max_col=merged.max_col) for merged in sheet.merged_cells.ranges]
    view = sheet.views.sheetView[0] if getattr(sheet, 'views', None) and getattr(sheet.views, 'sheetView', None) else None
    raw_zoom = getattr(view, 'zoomScale', None) if view is not None else None
    zoom_scale = raw_zoom / 100 if isinstance(raw_zoom, (int, float)) and math.isfinite(raw_zoom) and raw_zoom > 0 else 1.0
    layout = {
        'default_row_height': default_row, 'default_column_width': default_col,
        'row_heights': row_heights, 'column_widths': column_widths,
        'hidden_rows': hidden_rows, 'hidden_columns': hidden_columns,
        'merges': merges, 'show_gridlines': (view.showGridLines is not False) if view is not None else True,
        'default_style': _font_style(normal, workbook), 'images': [],
        'charts': [], 'zoom_scale': zoom_scale,
    }
    bordered = [cell for cell in sheet._cells.values() if any(getattr(cell.border, side) and getattr(cell.border, side).style for side in ('left', 'right', 'top', 'bottom'))]
    cell_b6 = sheet._cells.get((6, 2))
    cell_b18 = sheet._cells.get((18, 2))
    standard_form = 'FICHA' in str(cell_b6.value if cell_b6 is not None else '').upper() and str(cell_b18.value if cell_b18 is not None else '').strip().casefold() == 'marca'
    form = bool((standard_form or re.fullmatch(r'(?:(?:motor|ficha)[ _-]*)?\d+', sheet.title.strip(), re.I)) and len(merges) >= 5 and len(bordered) >= 20)
    bordered_ids = {id(cell) for cell in bordered}
    meaningful = bordered if form else [
        cell for cell in sheet._cells.values()
        if cell.value is not None or cell.fill.patternType == 'solid' or id(cell) in bordered_ids
    ]
    if meaningful:
        layout['content_bounds'] = {
            'min_row': min(cell.row for cell in meaningful), 'max_row': max(cell.row for cell in meaningful),
            'min_col': min(cell.column for cell in meaningful), 'max_col': max(cell.column for cell in meaningful),
        }
        # A logical table column may span several physical Excel columns.
        # Include the full merged extent, especially Sector (F:H) in Listado.
        for merge in merges:
            bounds = layout['content_bounds']
            bounds['min_row'] = min(bounds['min_row'], merge['min_row'])
            bounds['max_row'] = max(bounds['max_row'], merge['max_row'])
            bounds['min_col'] = min(bounds['min_col'], merge['min_col'])
            bounds['max_col'] = max(bounds['max_col'], merge['max_col'])
    layout['presentation'] = 'form' if form else 'grid'
    if any(cell.data_type == 'f' for cell in sheet._cells.values()):
        layout['has_formulas'] = True
        layout['calculation_notice'] = (
            'Las fórmulas muestran el último resultado guardado en Excel y no se recalculan aquí. '
            'Después de editar, ese resultado puede estar desactualizado; descargue y recalcule el libro en Excel.'
        )
    for image in sheet._images:
        try:
            anchor = image.anchor
            marker = anchor._from
            x = sum(0 if index in hidden_columns else column_widths.get(str(index), default_col) for index in range(1, marker.col + 1)) + marker.colOff / 9525
            y = sum(0 if index in hidden_rows else row_heights.get(str(index), default_row) for index in range(1, marker.row + 1)) + marker.rowOff / 9525
            width, height = image.width, image.height
            if hasattr(anchor, 'ext'):
                width, height = anchor.ext.cx / 9525, anchor.ext.cy / 9525
            elif hasattr(anchor, 'to'):
                end = anchor.to
                width = sum(0 if index in hidden_columns else column_widths.get(str(index), default_col) for index in range(1, end.col + 1)) + end.colOff / 9525 - x
                height = sum(0 if index in hidden_rows else row_heights.get(str(index), default_row) for index in range(1, end.row + 1)) + end.rowOff / 9525 - y
            payload = image._data()
            layout['images'].append({'src': f'data:image/{image.format};base64,' + base64.b64encode(payload).decode('ascii'), 'x': x, 'y': y, 'width': width, 'height': height})
        except (AttributeError, OSError, ValueError, TypeError):
            # Unsupported drawing types remain intact in the original XLSX.
            continue
    metadata['layout'] = layout
    if sheet.sheet_state != 'visible':
        metadata['state'] = sheet.sheet_state
    return metadata


def cell_value(value):
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if value is not None and type(value) not in (str, int, float, bool):
        return getattr(value, 'text', None) or str(value)
    return value


def _format_date(value, number_format):
    if isinstance(value, timedelta):
        total = int(value.total_seconds())
        if '[h]' in number_format.lower():
            return f'{total // 3600}:{abs(total) % 3600 // 60:02}:{abs(total) % 60:02}'
        return str(value)
    if not isinstance(value, (date, datetime, time)):
        return str(value)
    pattern = re.sub(r'\[([^hms\]]|[^\]]{2,})\]', '', number_format, flags=re.I)
    tokens = re.findall(r'"[^"]*"|\\.|AM/PM|A/P|\[[hms]+\]|[ymdhs]+|.', pattern, flags=re.I)
    output = []
    twelve_hour = bool(re.search(r'AM/PM|A/P', pattern, flags=re.I))
    for index, token in enumerate(tokens):
        lower = token.lower()
        if token.startswith('"'):
            output.append(token[1:-1])
        elif token.startswith('\\'):
            output.append(token[1:])
        elif lower in ('am/pm', 'a/p'):
            mark = 'AM' if getattr(value, 'hour', 0) < 12 else 'PM'
            output.append(mark if lower == 'am/pm' else mark[0])
        elif lower.startswith('y'):
            year = getattr(value, 'year', 1900)
            output.append(f'{year % 100:02}' if len(token) <= 2 else f'{year:04}')
        elif lower.startswith('d'):
            day = getattr(value, 'day', 1)
            output.append(value.strftime('%A' if len(token) >= 4 else '%a') if len(token) >= 3 else (f'{day:02}' if len(token) == 2 else str(day)))
        elif lower.startswith('m'):
            neighbors = ''.join(tokens[max(0, index - 2):index] + tokens[index + 1:index + 3]).lower()
            minute = 'h' in neighbors or 's' in neighbors
            number = getattr(value, 'minute' if minute else 'month', 0 if minute else 1)
            if not minute and len(token) >= 3:
                output.append(value.strftime('%B' if len(token) >= 4 else '%b')[:1] if len(token) >= 5 else value.strftime('%B' if len(token) >= 4 else '%b'))
            else:
                output.append(f'{number:02}' if len(token) >= 2 else str(number))
        elif lower.startswith('h'):
            hour = getattr(value, 'hour', 0)
            hour = (hour % 12 or 12) if twelve_hour else hour
            output.append(f'{hour:02}' if len(token) >= 2 else str(hour))
        elif lower.startswith('s'):
            second = getattr(value, 'second', 0)
            output.append(f'{second:02}' if len(token) >= 2 else str(second))
        else:
            output.append(token)
    return ''.join(output)


def formatted_value(value, number_format='General', epoch=None):
    """Render the common Excel date, decimal, currency and percentage formats.

    The raw value is sent separately for editing. Formula displays use the last
    result stored by Excel, rather than replacing that result with formula text.
    """
    number_format = number_format or 'General'
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'TRUE' if value else 'FALSE'
    if isinstance(value, (date, datetime, time, timedelta)):
        return _format_date(value, number_format if number_format != 'General' else 'yyyy-mm-dd hh:mm:ss')
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return str(value)
    if is_date_format(number_format):
        try:
            return _format_date(from_excel(value, epoch=epoch), number_format)
        except (ValueError, OverflowError, TypeError):
            return str(value)
    sections = re.split(r';(?=(?:[^"]*"[^"]*")*[^"]*$)', number_format)
    section = sections[1] if value < 0 and len(sections) > 1 else sections[2] if value == 0 and len(sections) > 2 else sections[0]
    if not section:
        return ''
    # Remove color/condition tokens and expose locale-tagged currency symbols.
    section = re.sub(r'\[\$([^\]-]*)[^\]]*\]', lambda match: '"' + match[1] + '"', section)
    section = re.sub(r'\[[^\]]*\]', '', section)
    section = re.sub(r'_.|\*.', '', section)
    if section.lower() == 'general' or not re.search(r'[0#?]', section):
        if section.lower() == 'general':
            return f'{value:g}' if isinstance(value, float) else str(value)
        return re.sub(r'"([^"]*)"|\\(.)', lambda match: match[1] if match[1] is not None else match[2], section).replace('@', str(value))
    # Quoted strings are literals, never numeric placeholders.
    literal_parts = []
    def literal(match):
        literal_parts.append(match[1] if match[1] is not None else match[2])
        return chr(0xE000 + len(literal_parts) - 1)
    pattern = re.sub(r'"([^"]*)"|\\(.)', literal, section)
    match = re.search(r'[0#?][0#?,]*(?:\.[0#?]+)?(?:[Ee][+-]?0+)?(?:\s+[0#?]+/[0#?]+)?', pattern)
    if not match:
        return str(value)
    prefix, token, suffix = pattern[:match.start()], match[0], pattern[match.end():]
    amount = abs(value) if value < 0 and len(sections) > 1 else value
    amount *= 100 ** pattern.count('%')
    scale = len(re.match(r',*', suffix)[0])
    if scale:
        amount /= 1000 ** scale
        suffix = suffix[scale:]
    if '/' in token:
        denominator_length = len(token.split('/')[-1])
        fraction = Fraction(abs(amount) % 1).limit_denominator(10 ** denominator_length - 1)
        whole = int(abs(amount))
        rendered = f'{whole} {fraction.numerator}/{fraction.denominator}' if whole else f'{fraction.numerator}/{fraction.denominator}'
        if amount < 0:
            rendered = '-' + rendered
    else:
        decimals = len(token.split('.')[1].split('E')[0].split('e')[0]) if '.' in token else 0
        if 'e' in token.lower():
            rendered = f'{amount:.{decimals}E}'
        else:
            try:
                rounded = Decimal(str(amount)).quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)
            except InvalidOperation:
                rounded = amount
            rendered = format(rounded, f',.{decimals}f' if ',' in token else f'.{decimals}f')
            if '.' in token:
                optional = len(token.split('.')[1]) - len(token.split('.')[1].rstrip('#?'))
                while optional and rendered.endswith('0'):
                    rendered = rendered[:-1]
                    optional -= 1
                rendered = rendered.rstrip('.')
            zeros = len(token.split('.')[0].replace(',', '').replace('#', '').replace('?', ''))
            if zeros > 1 and ',' not in token:
                sign = '-' if rendered.startswith('-') else ''
                rendered = sign + rendered.lstrip('-').zfill(zeros + (decimals + 1 if decimals else 0))
    result = prefix + rendered + suffix
    for index, text in enumerate(literal_parts):
        result = result.replace(chr(0xE000 + index), text)
    return result


def _extract_sheet_cells(sheet, workbook, sheet_name, row, col, rows, cols, content_for_cached):
    merge_anchors = {
        (merged.min_row, merged.min_col): merged
        for merged in sheet.merged_cells.ranges
        if row <= merged.min_row < row + rows and col <= merged.min_col < col + cols
    }
    formula_positions = []
    raw_cells = []
    # iter_rows creates Cell objects even for every untouched position in a window.
    for row_index in range(row, row + rows):
        for column_index in range(col, col + cols):
            cell = sheet._cells.get((row_index, column_index))
            merge = merge_anchors.get((row_index, column_index))
            if cell is not None and (cell.value is not None or cell.has_style):
                raw_cells.append((row_index, column_index, cell, merge))
                if cell.data_type == 'f':
                    formula_positions.append((row_index, column_index))
            elif merge is not None:
                raw_cells.append((row_index, column_index, None, merge))
    cached_values = {}
    if formula_positions:
        with _cached_workbook(content_for_cached, data_only=True) as cached:
            cached_sheet = cached[sheet_name]
            for r_idx, c_idx in formula_positions:
                c_cell = cached_sheet._cells.get((r_idx, c_idx))
                cached_values[(r_idx, c_idx)] = c_cell.value if c_cell is not None else None
    cells = []
    for row_index, column_index, cell, merge in raw_cells:
        if cell is None:
            style_dict = _merged_outer_borders(sheet, workbook, merge, {})
            if style_dict:
                cells.append({'row': row_index, 'col': column_index, 'value': None, 'display': '', 'style': style_dict})
            continue
        value = cell.value
        display_value = cached_values.get((row_index, column_index)) if cell.data_type == 'f' else value
        try:
            fmt = cell.number_format
        except (IndexError, KeyError):
            fmt = 'General'
        item = {'row': row_index, 'col': column_index, 'value': cell_value(value), 'display': formatted_value(display_value, fmt, workbook.epoch)}
        if cell.data_type == 'f':
            item['formula_cached'] = display_value is not None
            if display_value is None:
                item['display'] = cell_value(value)
        style_dict = cell_style(cell, workbook) if cell.has_style else {}
        if merge is not None:
            _merged_outer_borders(sheet, workbook, merge, style_dict)
        if style_dict:
            item['style'] = style_dict
        if isinstance(display_value, (int, float)) and not isinstance(display_value, bool):
            item.setdefault('style', {})['textAlign'] = item.get('style', {}).get('textAlign', 'right')
        cells.append(item)
    return {'sheet': sheet_name, 'row': row, 'col': col, 'rows': rows, 'cols': cols, 'cells': cells}


def read_cells(content, sheet_name, row, col, rows, cols):
    positive_integer(row, 'Fila', MAX_ROWS)
    positive_integer(col, 'Columna', MAX_COLUMNS)
    positive_integer(rows, 'Cantidad de filas', MAX_WINDOW_ROWS)
    positive_integer(cols, 'Cantidad de columnas', MAX_WINDOW_COLUMNS)
    if row + rows - 1 > MAX_ROWS or col + cols - 1 > MAX_COLUMNS:
        raise ValidationError('El rango solicitado supera las dimensiones de Excel.')
    raw = bytes(content)
    if not sheet_name:
        entries = sheet_names_and_states(raw)
        if entries:
            sheet_name = entries[0][0]
    single = extract_single_sheet_zip(raw, sheet_name) if sheet_name else None
    source = single if single is not None else raw
    with _cached_workbook(source, data_only=False) as workbook:
        sheet_name = sheet_name or workbook.sheetnames[0]
        if sheet_name not in workbook.sheetnames:
            raise ValidationError('La hoja solicitada no existe.')
        return _extract_sheet_cells(workbook[sheet_name], workbook, sheet_name, row, col, rows, cols, source)


def inspect_sheet_for_viewer(
    content, sheet_name, *, original_state='visible',
    include_initial_tile=True, tile_rows=100, tile_cols=20, inspect_motor_data=False,
):
    """Build viewer layout, initial visible tile, and optional motor fingerprints in a single open."""
    raw = bytes(content)
    single = extract_single_sheet_zip(raw, sheet_name)
    if single is None:
        raise ValidationError('La hoja solicitada no existe.')
    with _cached_workbook(single, data_only=False) as workbook:
        if sheet_name not in workbook.sheetnames:
            raise ValidationError('La hoja solicitada no existe.')
        sheet = workbook[sheet_name]
        meta = sheet_metadata(sheet, workbook)
        if original_state and original_state != 'visible':
            meta['state'] = original_state
        elif original_state == 'visible':
            meta.pop('state', None)
        from .workbook_charts import add_chart_layouts
        add_chart_layouts(single, workbook, [meta])
        initial_tile = None
        if include_initial_tile:
            layout = meta.get('layout') or {}
            bounds = layout.get('content_bounds') if layout.get('presentation') == 'form' else None
            start_row = ((bounds['min_row'] - 1) // tile_rows) * tile_rows + 1 if bounds else 1
            start_col = ((bounds['min_col'] - 1) // tile_cols) * tile_cols + 1 if bounds else 1
            initial_tile = _extract_sheet_cells(
                sheet, workbook, sheet_name, start_row, start_col, tile_rows, tile_cols, single,
            )
        motor_fingerprint = motor_filled = data_fingerprint = None
        if inspect_motor_data:
            from .motor_service import inspect_single_motor_sheet
            motor_fingerprint, motor_filled, data_fingerprint = inspect_single_motor_sheet(sheet)
        return {
            'sheet': meta,
            'initial_tile': initial_tile,
            'motor_fingerprint': motor_fingerprint,
            'motor_filled': motor_filled,
            'data_fingerprint': data_fingerprint,
        }


_XML_PREFIX = r'(?:[A-Za-z_][\w.-]*:)?'
_CELL_XML = re.compile(r'<(?P<tag>' + _XML_PREFIX + r'c)\b(?P<attrs>[^>]*?)(?:\s*/>|>(?P<body>.*?)</(?P=tag)\s*>)', re.S)
_ROW_XML = re.compile(r'<(?P<tag>' + _XML_PREFIX + r'row)\b(?P<attrs>[^>]*?)(?:\s*/>|>(?P<body>.*?)</(?P=tag)\s*>)', re.S)
_FORMULA_XML = re.compile(r'<(?P<tag>' + _XML_PREFIX + r'f)\b(?P<attrs>[^>]*?)(?:\s*/>|>(?P<body>.*?)</(?P=tag)\s*>)', re.S)


def _attribute(attributes, name):
    found = re.search(r'\b' + re.escape(name) + r'\s*=\s*([\'"])(.*?)\1', attributes)
    return found[2] if found else None


def _value_xml(tag, attributes, old_body, value):
    prefix = tag[:-1]
    attributes = re.sub(r'\s+t\s*=\s*([\'"]).*?\1', '', attributes)
    # Retain extensions and metadata children, replacing only the cell value.
    body = re.sub(r'<' + _XML_PREFIX + r'(?:f|v|is)\b[^>]*(?:/>|>.*?</' + _XML_PREFIX + r'(?:f|v|is)\s*>)', '', old_body or '', flags=re.S)
    if value is None:
        payload = ''
    elif isinstance(value, str) and value.startswith('='):
        payload = f'<{prefix}f>{escape(value[1:])}</{prefix}f>'
    elif isinstance(value, str):
        attributes += ' t="inlineStr"'
        payload = f'<{prefix}is><{prefix}t xml:space="preserve">{escape(value)}</{prefix}t></{prefix}is>'
    elif isinstance(value, bool):
        attributes += ' t="b"'
        payload = f'<{prefix}v>{int(value)}</{prefix}v>'
    else:
        payload = f'<{prefix}v>{value}</{prefix}v>'
    if not payload and not body:
        return f'<{tag}{attributes}/>'
    return f'<{tag}{attributes}>{payload}{body}</{tag}>'


def _patch_row(match, edits, row_index, prefix):
    tag = match['tag'] if match else prefix + 'row'
    attributes = match['attrs'] if match else f' r="{row_index}"'
    body = match['body'] or '' if match else ''
    existing = {}
    for cell in _CELL_XML.finditer(body):
        ref = _attribute(cell['attrs'], 'r')
        letters = re.match(r'[A-Za-z]+', ref) if ref else None
        if letters:
            existing[column_index_from_string(letters[0].upper())] = cell
    replacements = []
    for edit in edits:
        col = edit['col']
        cell = existing.get(col)
        if cell:
            replacement = _value_xml(cell['tag'], cell['attrs'], cell['body'], edit['value'])
            replacements.append((cell.start(), cell.end(), col, replacement))
        else:
            following = [other for index, other in existing.items() if index > col]
            position = min((other.start() for other in following), default=len(body))
            replacement = _value_xml(prefix + 'c', f' r="{get_column_letter(col)}{row_index}"', '', edit['value'])
            replacements.append((position, position, col, replacement))
    # Descending column order makes multiple insertions at one offset sorted.
    for start, end, col, replacement in sorted(replacements, key=lambda item: (item[0], item[1], item[2]), reverse=True):
        body = body[:start] + replacement + body[end:]
    return f'<{tag}{attributes}>{body}</{tag}>'


def _expand_edited_shared_formulas(xml, edits, sheet):
    """Keep shared-formula dependents valid when their master is overwritten."""
    coordinates = {f'{get_column_letter(edit["col"])}{edit["row"]}' for edit in edits}
    affected = set()
    for cell in _CELL_XML.finditer(xml):
        if _attribute(cell['attrs'], 'r') not in coordinates:
            continue
        formula = _FORMULA_XML.search(cell['body'] or '')
        if formula and _attribute(formula['attrs'], 't') == 'shared' and formula['body']:
            affected.add(_attribute(formula['attrs'], 'si'))
    if not affected:
        return xml
    def expand(cell):
        body = cell['body'] or ''
        formula = _FORMULA_XML.search(body)
        if not formula or _attribute(formula['attrs'], 't') != 'shared' or _attribute(formula['attrs'], 'si') not in affected:
            return cell[0]
        value = sheet[_attribute(cell['attrs'], 'r')].value
        if not isinstance(value, str) or not value.startswith('='):
            # The overwritten master's new value is patched below.
            return cell[0]
        replacement = f'<{formula["tag"]}>{escape(value[1:])}</{formula["tag"]}>'
        body = body[:formula.start()] + replacement + body[formula.end():]
        return f'<{cell["tag"]}{cell["attrs"]}>{body}</{cell["tag"]}>'
    return _CELL_XML.sub(expand, xml)


def _patch_sheet_xml(payload, edits, sheet):
    xml = payload.decode('utf-8')
    xml = _expand_edited_shared_formulas(xml, edits, sheet)
    match = re.search(r'<(?P<tag>' + _XML_PREFIX + r'sheetData)\b(?P<attrs>[^>]*?)(?:\s*/>|>(?P<body>.*?)</(?P=tag)\s*>)', xml, re.S)
    if match is None:
        raise ValidationError('El Excel no contiene una tabla de celdas válida.')
    prefix = match['tag'][:-9]
    body = match['body'] or ''
    existing = {int(_attribute(item['attrs'], 'r')): item for item in _ROW_XML.finditer(body) if _attribute(item['attrs'], 'r')}
    by_row = {}
    for edit in edits:
        by_row.setdefault(edit['row'], []).append(edit)
    replacements = []
    for index, row_edits in by_row.items():
        row = existing.get(index)
        replacement = _patch_row(row, row_edits, index, prefix)
        if row:
            replacements.append((row.start(), row.end(), index, replacement))
        else:
            position = min((other.start() for number, other in existing.items() if number > index), default=len(body))
            replacements.append((position, position, index, replacement))
    for start, end, index, replacement in sorted(replacements, key=lambda item: (item[0], item[1], item[2]), reverse=True):
        body = body[:start] + replacement + body[end:]
    xml = xml[:match.start()] + f'<{match["tag"]}{match["attrs"]}>{body}</{match["tag"]}>' + xml[match.end():]
    # Update the used range so new cells remain visible after reopening.
    dimension = sheet.calculate_dimension()
    xml = re.sub(r'(<' + _XML_PREFIX + r'dimension\b[^>]*\bref\s*=\s*)([\'"])(.*?)\2', lambda item: item[1] + quoteattr(dimension), xml, count=1)
    return xml.encode('utf-8')


def _drop_calc_chain_parts(parts):
    """Drop stale calcChain.xml and request recalculation on load."""
    from .xlsx_package import resolve, xml as serialize_xml
    by_lower = {name.lower(): name for name in parts}
    removed = set()
    rels_name = by_lower.get('xl/_rels/workbook.xml.rels')
    if rels_name:
        try:
            relations = ET.fromstring(parts[rels_name])
            rels_changed = False
            for item in list(relations):
                if (item.get('Type') or '').endswith('/calcChain'):
                    target = resolve('xl/workbook.xml', (item.get('Target') or '').replace('\\', '/'))
                    actual = by_lower.get(target.lower())
                    if actual:
                        parts.pop(actual, None)
                        removed.add(actual.lower())
                    relations.remove(item)
                    rels_changed = True
            if rels_changed:
                parts[rels_name] = serialize_xml(relations, parts[rels_name])
        except (ET.ParseError, KeyError):
            pass
    chain_name = by_lower.get('xl/calcchain.xml')
    if chain_name:
        parts.pop(chain_name, None)
        removed.add(chain_name.lower())
    if not removed:
        return
    ct_name = by_lower.get('[content_types].xml')
    if ct_name:
        try:
            types = ET.fromstring(parts[ct_name])
            ct_changed = False
            for item in list(types):
                if item.tag.endswith('Override') and (item.get('PartName') or '').lstrip('/').lower() in removed:
                    types.remove(item)
                    ct_changed = True
            if ct_changed:
                parts[ct_name] = serialize_xml(types, parts[ct_name])
        except (ET.ParseError, KeyError):
            pass
    book_name = by_lower.get('xl/workbook.xml')
    if book_name:
        try:
            wb_ns = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
            book = ET.fromstring(parts[book_name])
            calc = book.find(wb_ns + 'calcPr')
            if calc is None:
                calc = ET.Element(wb_ns + 'calcPr')
                ext = book.find(wb_ns + 'extLst')
                book.insert(list(book).index(ext) if ext is not None else len(book), calc)
            calc.set('fullCalcOnLoad', '1')
            parts[book_name] = serialize_xml(book, parts[book_name])
        except (ET.ParseError, KeyError):
            pass


def _lossless_values(content, edits, workbook):
    """Patch cell XML without resaving drawings, styles, charts or extensions.

    openpyxl cannot round-trip every OOXML drawing/extension. Copying every
    untouched ZIP member protects these original parts during ordinary edits.
    """
    output = BytesIO()
    with ZipFile(BytesIO(bytes(content))) as original:
        paths = _sheet_paths(original)
        grouped = {}
        for edit in edits:
            grouped.setdefault(edit['sheet'], {})[(edit['row'], edit['col'])] = edit
        changed = {paths[name]: _patch_sheet_xml(original.read(paths[name]), list(items.values()), workbook[name]) for name, items in grouped.items()}
        parts = {info.filename: (changed[info.filename] if info.filename in changed else original.read(info.filename))
                 for info in original.infolist()}
        _drop_calc_chain_parts(parts)
        with ZipFile(output, 'w') as result:
            result.comment = original.comment
            for info in original.infolist():
                if info.filename in parts:
                    result.writestr(info, parts[info.filename])
    return output.getvalue()


def _sheet_paths(archive):
    namespace = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
    rel_namespace = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
    by_lower = {name.lower(): name for name in archive.namelist()}
    book_name = by_lower.get('xl/workbook.xml', 'xl/workbook.xml')
    rels_name = by_lower.get('xl/_rels/workbook.xml.rels', 'xl/_rels/workbook.xml.rels')
    book = ET.fromstring(archive.read(book_name))
    targets = {item.get('Id'): item.get('Target') for item in ET.fromstring(archive.read(rels_name))} if rels_name in by_lower.values() else {}
    paths = {}
    for item in book.find(namespace + 'sheets'):
        target = targets.get(item.get(rel_namespace + 'id'))
        if not target:
            continue
        target = target.replace('\\', '/')
        resolved = target.lstrip('/') if target.startswith('/') else posixpath.normpath(posixpath.join('xl', target))
        paths[item.get('name')] = by_lower.get(resolved.lower(), resolved)
    return paths


def _extend_styles(original, generated):
    """Append any styles materialized by merged cells, keeping original styles."""
    try:
        original_root, generated_root = ET.fromstring(original), ET.fromstring(generated)
    except ET.ParseError:
        return generated
    xml = original.decode('utf-8')
    for name in ('numFmts', 'fonts', 'fills', 'borders', 'cellStyleXfs', 'cellXfs', 'cellStyles', 'dxfs'):
        namespace = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
        before, after = original_root.find(namespace + name), generated_root.find(namespace + name)
        old_count = len(before) if before is not None else 0
        if after is None or len(after) <= old_count:
            continue
        extra = ''.join(ET.tostring(item, encoding='unicode') for item in list(after)[old_count:])
        match = re.search(r'<(?P<tag>' + _XML_PREFIX + name + r')\b(?P<attrs>[^>]*?)(?:\s*/>|>(?P<body>.*?)</(?P=tag)\s*>)', xml, re.S)
        if match:
            attributes = re.sub(r'\bcount\s*=\s*([\'"]).*?\1', f'count="{len(after)}"', match['attrs'])
            replacement = f'<{match["tag"]}{attributes}>{match["body"] or ""}{extra}</{match["tag"]}>'
            xml = xml[:match.start()] + replacement + xml[match.end():]
        else:
            # A newly needed numFmts collection belongs before fonts.
            replacement = f'<{name} xmlns="{namespace[1:-1]}" count="{len(after)}">{extra}</{name}>'
            position = re.search(r'<' + _XML_PREFIX + r'fonts\b', xml) if name == 'numFmts' else re.search(r'</' + _XML_PREFIX + r'styleSheet\s*>', xml)
            if position is None:
                continue
            xml = xml[:position.start()] + replacement + xml[position.start():]
    return xml.encode('utf-8')


def _lossless_structural(content, operations, edits, workbook):
    """Keep the original package even for existing interior insertion actions.

    Only the affected cell tables and any newly materialized style records come
    from the temporary writer. Original drawing/extension relationships remain.
    As with openpyxl insertion, formulas and drawing anchors are not translated.
    """
    stream = BytesIO()
    workbook.save(stream)
    output = BytesIO()
    with ZipFile(BytesIO(bytes(content))) as original, ZipFile(stream) as generated:
        old_paths, new_paths = _sheet_paths(original), _sheet_paths(generated)
        changed_names = {item['sheet'] for item in operations + edits}
        changed = {}
        for name in changed_names:
            old_xml = original.read(old_paths[name]).decode('utf-8')
            new_xml = generated.read(new_paths[name]).decode('utf-8')
            clone_layout = any(item.get('sheet') == name and item.get('copy_from') is not None for item in operations)
            has_ops = any(item.get('sheet') == name for item in operations)
            tags = ('sheetData', 'dimension', 'cols', 'mergeCells') if clone_layout else (('sheetData', 'dimension', 'mergeCells') if has_ops else ('sheetData', 'dimension'))
            for tag in tags:
                pattern = r'<(?P<tag>' + _XML_PREFIX + tag + r')\b[^>]*(?:\s*/>|>.*?</(?P=tag)\s*>)'
                replacement = re.search(pattern, new_xml, re.S)
                if replacement:
                    # A source workbook may use namespace prefixes without a
                    # default namespace. The replacement declares its own.
                    fragment = re.sub(r'^(<[^\s>/]+)', r'\1 xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"', replacement[0], count=1)
                    if re.search(pattern, old_xml, re.S):
                        old_xml = re.sub(pattern, lambda match: fragment, old_xml, count=1, flags=re.S)
                    elif tag == 'cols':
                        point = re.search(r'<' + _XML_PREFIX + r'sheetData\b', old_xml)
                        if point:
                            old_xml = old_xml[:point.start()] + fragment + old_xml[point.start():]
            changed[old_paths[name]] = old_xml.encode('utf-8')
        old_by_lower = {n.lower(): n for n in original.namelist()}
        new_by_lower = {n.lower(): n for n in generated.namelist()}
        old_styles_name = old_by_lower.get('xl/styles.xml')
        new_styles_name = new_by_lower.get('xl/styles.xml')
        if old_styles_name and new_styles_name:
            changed[old_styles_name] = _extend_styles(original.read(old_styles_name), generated.read(new_styles_name))
        elif new_styles_name:
            changed['xl/styles.xml'] = generated.read(new_styles_name)
        parts = {info.filename: changed.get(info.filename, original.read(info.filename)) for info in original.infolist()}
        if 'xl/styles.xml' in changed and not old_styles_name:
            parts['xl/styles.xml'] = changed['xl/styles.xml']
        _drop_calc_chain_parts(parts)
        with ZipFile(output, 'w') as target:
            target.comment = original.comment
            for info in original.infolist():
                if info.filename in parts:
                    target.writestr(info, parts[info.filename])
            if 'xl/styles.xml' in parts and not old_styles_name:
                target.writestr('xl/styles.xml', parts['xl/styles.xml'])
    return output.getvalue()


def edited_document(content, edits, operations, *, compare_previous=False, include_sheets=True):
    if not isinstance(edits, list) or len(edits) > 5000:
        raise ValidationError('Guarde como máximo 5.000 celdas por operación.')
    if not isinstance(operations, list) or len(operations) > 100:
        raise ValidationError('Guarde como máximo 100 inserciones de filas o columnas por operación.')
    raw = bytes(content)
    target_sheets = {edit.get('sheet') for edit in edits if isinstance(edit, dict)} if edits else set()
    load_source = raw
    if not operations and len(target_sheets) == 1:
        only_sheet = next(iter(target_sheets))
        if isinstance(only_sheet, str) and only_sheet:
            extracted = extract_single_sheet_zip(raw, only_sheet)
            if extracted is not None:
                load_source = extracted
    workbook = load_document(load_source, read_only=False)
    try:
        can_patch = True
        appended_cells = []
        for operation in operations:
            if not isinstance(operation, dict) or operation.get('sheet') not in workbook.sheetnames:
                raise ValidationError('La operación debe indicar una hoja existente.')
            sheet = workbook[operation['sheet']]
            kind = operation.get('type')
            clone = operation.get('copy_from')
            if clone is not None:
                positive_integer(clone, 'Fila o columna de origen', MAX_ROWS if kind == 'insert_row' else MAX_COLUMNS)
                can_patch = False
            if kind == 'insert_row':
                index = positive_integer(operation.get('index'), 'Fila', MAX_ROWS)
                if (sheet.max_row or 1) >= MAX_ROWS:
                    raise ValidationError('No se pueden insertar más filas en esta hoja.')
                can_patch = can_patch and index > (sheet.max_row or 1)
                styles = [copy(sheet.cell(clone, col)._style) for col in range(1, sheet.max_column + 1)] if clone is not None else []
                merges = [(item.min_col, item.max_col) for item in sheet.merged_cells.ranges if item.min_row == clone and item.max_row == clone] if clone is not None else []
                height = sheet.row_dimensions[clone].height if clone is not None else None
                sheet.insert_rows(index)
                for col, style in enumerate(styles, 1):
                    sheet.cell(index, col)._style = style
                for first, last in merges:
                    sheet.merge_cells(start_row=index, end_row=index, start_column=first, end_column=last)
                if height is not None:
                    sheet.row_dimensions[index].height = height
                sheet.cell(index, 1, '')
                appended_cells.append({'sheet': operation['sheet'], 'row': index, 'col': 1, 'value': ''})
            elif kind == 'insert_column':
                index = positive_integer(operation.get('index'), 'Columna', MAX_COLUMNS)
                if (sheet.max_column or 1) >= MAX_COLUMNS:
                    raise ValidationError('No se pueden insertar más columnas en esta hoja.')
                can_patch = can_patch and index > (sheet.max_column or 1)
                source_cells = {}
                source_width = None
                header_merges = []
                if clone is not None:
                    through = operation.get('extend_header_through_row', 0)
                    if type(through) is not int or not 0 <= through <= MAX_ROWS:
                        raise ValidationError('La fila del encabezado no es válida.')
                    rows = {row for row, col in sheet._cells if col == clone}
                    source_start = clone
                    for row in rows:
                        merge = next((item for item in sheet.merged_cells.ranges if item.min_row <= row <= item.max_row and item.min_col <= clone <= item.max_col), None)
                        source_col = merge.min_col if merge else clone
                        if row > through:
                            source_start = min(source_start, source_col)
                        source_cells[row] = copy(sheet.cell(row, source_col)._style)
                    widths = []
                    for col in range(source_start, clone + 1):
                        dimension = next((value for key, value in sheet.column_dimensions.items() if (value.min or column_index_from_string(key)) <= col <= (value.max or value.min or column_index_from_string(key))), None)
                        widths.append(dimension.width if dimension is not None else sheet.sheet_format.defaultColWidth or 9.14)
                    source_width = sum(widths)
                    header_merges = [str(item) for item in sheet.merged_cells.ranges if item.max_col == index-1 and item.max_row <= through]
                sheet.insert_cols(index)
                for row, style in source_cells.items():
                    sheet.cell(row, index)._style = style
                if source_width is not None:
                    # Split any multi-column span overlapping index so Excel never sees overlapping <col> definitions.
                    for col_key, existing_dim in list(sheet.column_dimensions.items()):
                        c_min = existing_dim.min or column_index_from_string(col_key)
                        c_max = existing_dim.max or c_min
                        if c_min <= index <= c_max and c_min != c_max:
                            orig_dim = copy(existing_dim)
                            del sheet.column_dimensions[col_key]
                            if c_min < index:
                                left = copy(orig_dim)
                                left.min, left.max = c_min, index - 1
                                left.index = get_column_letter(c_min)
                                sheet.column_dimensions[left.index] = left
                            if c_max > index:
                                right = copy(orig_dim)
                                right.min, right.max = index + 1, c_max
                                right.index = get_column_letter(index + 1)
                                sheet.column_dimensions[right.index] = right
                    dimension = sheet.column_dimensions[get_column_letter(index)]
                    dimension.min = dimension.max = index
                    dimension.width = source_width
                for address in header_merges:
                    from openpyxl.worksheet.cell_range import CellRange
                    merged = CellRange(address)
                    sheet.unmerge_cells(address)
                    sheet.merge_cells(start_row=merged.min_row, end_row=merged.max_row, start_column=merged.min_col, end_column=index)
                sheet.cell(1, index, '')
                appended_cells.append({'sheet': operation['sheet'], 'row': 1, 'col': index, 'value': ''})
            else:
                raise ValidationError('La operación de filas o columnas no es válida.')
        for edit in edits:
            if not isinstance(edit, dict) or edit.get('sheet') not in workbook.sheetnames:
                raise ValidationError('Cada celda debe indicar una hoja existente.')
            if 'value' not in edit:
                raise ValidationError('Cada celda debe indicar el valor que desea guardar.')
            row = positive_integer(edit.get('row'), 'Fila', MAX_ROWS)
            col = positive_integer(edit.get('col'), 'Columna', MAX_COLUMNS)
            value = edit.get('value')
            if value is not None and type(value) not in (str, int, float, bool):
                raise ValidationError('El valor de una celda debe ser texto, un número, un booleano o vacío.')
            if isinstance(value, float) and not math.isfinite(value):
                raise ValidationError('El número de la celda no es válido.')
            if isinstance(value, str) and (len(value) > 32767 or ILLEGAL_CHARACTERS_RE.search(value)):
                raise ValidationError('El texto contiene caracteres no válidos o supera 32.767 caracteres.')
            cell = workbook[edit['sheet']].cell(row, col)
            if compare_previous and cell_value(cell.value) not in (edit['previous'], value):
                raise ValidationError('Otro usuario modificó la misma celda. Revisa el cambio pendiente.', code='draft_conflict')
            if cell.__class__.__name__ == 'MergedCell':
                raise ValidationError('Edite la celda superior izquierda de la combinación de celdas.')
            cell.value = value
        if can_patch:
            all_edits = appended_cells + edits
            updated = _lossless_values(raw, all_edits, workbook) if all_edits else raw
        else:
            updated = _lossless_structural(raw, operations, edits, workbook)
        return updated, (document_sheets(updated) if include_sheets else None)
    except ValidationError:
        raise
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValidationError('No se pudieron aplicar los cambios al Excel.') from exc
    finally:
        workbook.close()
