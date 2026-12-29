"""Compose XLSX sheets at the package level, preserving drawings and charts."""
from collections import OrderedDict
from copy import deepcopy
import hashlib
from io import BytesIO
import posixpath
import re
import json
from threading import Lock
from uuid import UUID, uuid4
from xml.etree import ElementTree as ET
from xml.sax.saxutils import quoteattr
from zipfile import BadZipFile, ZipFile, ZIP_DEFLATED

from django.core.exceptions import ValidationError
from openpyxl.styles.numbers import BUILTIN_FORMATS, is_datetime
from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH, from_excel, to_excel

S = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
P = 'http://schemas.openxmlformats.org/package/2006/relationships'
CT = 'http://schemas.openxmlformats.org/package/2006/content-types'
CP = 'http://schemas.openxmlformats.org/officeDocument/2006/custom-properties'
VT = 'http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes'


def xml(root, original=None):
    result = ET.tostring(root, encoding='utf-8', xml_declaration=True)
    if original:
        # ElementTree keeps expanded tag names but drops namespace aliases used
        # only in values such as mc:Ignorable="x14ac xr". Retain these aliases
        # so Excel can read extension data without repairing the package.
        namespaces = {}
        for _, (prefix, uri) in ET.iterparse(BytesIO(original), events=('start-ns',)):
            if prefix and prefix != 'xml':
                namespaces.setdefault(prefix, uri)
        text = result.decode('utf-8')
        start = text.index('<', text.index('?>') + 2) if '<?xml' in text else 0
        end = text.index('>', start)
        additions = ''.join(f' xmlns:{prefix}={quoteattr(uri)}' for prefix, uri in namespaces.items()
            if not re.search(r'\bxmlns:' + re.escape(prefix) + r'=', text[start:end]))
        if additions:
            position = end - 1 if text[end - 1] == '/' else end
            text = text[:position] + additions + text[position:]
        result = text.encode('utf-8')
    return result


def package(content):
    with ZipFile(BytesIO(bytes(content))) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def packed(parts):
    output = BytesIO()
    with ZipFile(output, 'w', compression=ZIP_DEFLATED, compresslevel=1) as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
    return output.getvalue()


def relpath(part):
    return posixpath.join(posixpath.dirname(part), '_rels', posixpath.basename(part) + '.rels')


def resolve(part, target):
    return target.lstrip('/') if target.startswith('/') else posixpath.normpath(posixpath.join(posixpath.dirname(part), target))


def _part_key(parts, canonical):
    if canonical in parts:
        return canonical
    target = canonical.lower()
    return next((name for name in parts if name.lower() == target), canonical)


def sheet_names(content):
    with ZipFile(BytesIO(bytes(content))) as archive:
        by_lower = {name.lower(): name for name in archive.namelist()}
        book_name = by_lower.get('xl/workbook.xml', 'xl/workbook.xml')
        return [item.get('name') for item in ET.fromstring(archive.read(book_name)).find('{' + S + '}sheets')]


def read_sheet_origins(content):
    try:
        with ZipFile(BytesIO(bytes(content))) as archive:
            if 'docProps/custom.xml' not in archive.namelist():
                return {}
            for item in ET.fromstring(archive.read('docProps/custom.xml')):
                if item.get('name') == 'PlanMotorSheets' and len(item):
                    try:
                        data = json.loads(item[0].text)
                        return {name: UUID(value) for name, value in data.items() if isinstance(name, str)}
                    except (ValueError, TypeError, AttributeError):
                        return {}
    except (BadZipFile, ET.ParseError, KeyError):
        return {}
    return {}


def write_sheet_origins(content, origins):
    if not origins and not read_sheet_origins(content):
        return bytes(content)
    parts = package(content)
    original = parts.get('docProps/custom.xml')
    root = ET.fromstring(original) if original else ET.Element('{' + CP + '}Properties')
    for item in list(root):
        if item.get('name') == 'PlanMotorSheets':
            root.remove(item)
    if origins:
        pid = max([1] + [int(item.get('pid', '1')) for item in root]) + 1
        prop = ET.SubElement(root, '{' + CP + '}property', {'name': 'PlanMotorSheets', 'pid': str(pid), 'fmtid': '{D5CDD505-2E9C-101B-9397-08002B2CF9AE}'})
        ET.SubElement(prop, '{' + VT + '}lpwstr').text = json.dumps({name: str(value) for name, value in origins.items()}, ensure_ascii=False)
    parts['docProps/custom.xml'] = xml(root, original)
    types = ET.fromstring(parts['[Content_Types].xml'])
    if not any(item.get('PartName') == '/docProps/custom.xml' for item in types):
        ET.SubElement(types, '{' + CT + '}Override', {'PartName': '/docProps/custom.xml', 'ContentType': 'application/vnd.openxmlformats-officedocument.custom-properties+xml'})
    parts['[Content_Types].xml'] = xml(types)
    relations = ET.fromstring(parts['_rels/.rels'])
    if not any(item.get('Type', '').endswith('/custom-properties') for item in relations):
        ET.SubElement(relations, '{' + P + '}Relationship', {'Id': 'planMotorOrigins' + uuid4().hex[:8], 'Type': R + '/custom-properties', 'Target': 'docProps/custom.xml'})
    parts['_rels/.rels'] = xml(relations)
    return packed(parts)


def unique_name(names, requested):
    base = re.sub(r'[\\/*?:\[\]]', '-', str(requested)).strip().strip("'")[:31] or 'Motor'
    existing = {name.casefold() for name in names}
    name, index = base, 2
    while name.casefold() in existing:
        suffix = f' ({index})'
        name = base[:31-len(suffix)] + suffix
        index += 1
    return name


def recalculate(parts):
    by_lower = {name.lower(): name for name in parts}
    path = by_lower.get('xl/_rels/workbook.xml.rels', 'xl/_rels/workbook.xml.rels')
    relations = ET.fromstring(parts[path])
    for item in list(relations):
        if item.get('Type', '').endswith('/calcChain'):
            relations.remove(item)
            resolved = resolve('xl/workbook.xml', (item.get('Target') or '').replace('\\', '/'))
            actual = by_lower.get(resolved.lower())
            if actual:
                parts.pop(actual, None)
    parts[path] = xml(relations)
    book_path = by_lower.get('xl/workbook.xml', 'xl/workbook.xml')
    book = ET.fromstring(parts[book_path])
    calc = book.find('{' + S + '}calcPr')
    if calc is None:
        calc = ET.Element('{' + S + '}calcPr')
        extension = book.find('{' + S + '}extLst')
        book.insert(list(book).index(extension) if extension is not None else len(book), calc)
    calc.set('fullCalcOnLoad', '1')
    calc.set('forceFullCalc', '1')
    parts[book_path] = xml(book, parts[book_path])
    remaining = {name.lower() for name in parts}
    types_path = by_lower.get('[content_types].xml', '[Content_Types].xml')
    types = ET.fromstring(parts[types_path])
    for item in list(types):
        if item.tag.endswith('Override') and item.get('PartName', '').lstrip('/').lower() not in remaining:
            types.remove(item)
    parts[types_path] = xml(types)


def rename_sheet(content, old, requested):
    names = sheet_names(content)
    if old not in names:
        raise ValidationError('La hoja seleccionada no existe.')
    name = unique_name([value for value in names if value != old], requested)
    return arrange_sheets(content, {old: name}, names), name


def formula_rewriter(renames, tables=None):
    references = {}
    for old, new in renames.items():
        if old == new:
            continue
        replacement = "'" + new.replace("'", "''") + "'!"
        references[("'" + old.replace("'", "''") + "'!").casefold()] = replacement
        if re.fullmatch(r'[\w.]+', old):
            references[(old + '!').casefold()] = replacement
    table_names = {old.casefold(): new for old, new in (tables or {}).items() if old != new}
    if not references and not table_names:
        return lambda value: value
    replacements = {**references, **table_names}
    parts = [r'"(?:[^"]|"")*"']
    if references:
        parts.append(r'(?<![\w.\]])(?:' + '|'.join(map(re.escape, references)) + ')')
    if table_names:
        parts.append(r'(?<![\w.])(?:' + '|'.join(map(re.escape, table_names)) + r')(?=\[)')
    pattern = re.compile('|'.join(parts), re.IGNORECASE)

    def rewrite(value):
        if not value:
            return value
        return pattern.sub(lambda match: replacements.get(match[0].casefold(), match[0]), value)

    return rewrite


def arrange_sheets(content, renames, order):
    """Change tab names and positions without rebuilding individual sheets."""
    parts = package(content)
    book_path = _part_key(parts, 'xl/workbook.xml')
    book = ET.fromstring(parts[book_path])
    sheets = book.find('{' + S + '}sheets')
    original_order = [item.get('name') for item in sheets]
    nodes = dict(zip(original_order, list(sheets)))
    if len(order) != len(nodes) or set(order) != set(nodes):
        raise ValidationError('El orden del Excel no coincide con sus hojas.')
    if not renames and order == original_order:
        return bytes(content)
    rewrite = formula_rewriter(renames)

    for part, original in list(parts.items()):
        if not part.endswith('.xml') or not (part == book_path or (renames and part.startswith(('xl/worksheets/', 'xl/charts/', 'xl/tables/')))):
            continue
        root, changed = (book if part == book_path else ET.fromstring(original)), False
        for item in root.iter():
            local = item.tag.split('}')[-1]
            if local in ('f', 'formula', 'formula1', 'formula2', 'definedName', 'calculatedColumnFormula', 'totalsRowFormula') and item.text:
                text = rewrite(item.text)
                if text != item.text:
                    item.text, changed = text, True
            if local == 'hyperlink' and item.get('location'):
                location = rewrite(item.get('location'))
                if location != item.get('location'):
                    item.set('location', location)
                    changed = True
        if changed and part != book_path:
            parts[part] = xml(root, original)
    for old in order:
        nodes[old].set('name', renames.get(old, old))
    sheets[:] = [nodes[old] for old in order]
    positions = {name: index for index, name in enumerate(order)}
    definitions = book.find('{' + S + '}definedNames')
    if definitions is not None:
        for definition in definitions:
            if definition.get('localSheetId') is not None:
                index = int(definition.get('localSheetId'))
                if 0 <= index < len(original_order):
                    definition.set('localSheetId', str(positions[original_order[index]]))
    first = next((i for i, sheet in enumerate(sheets) if sheet.get('state', 'visible') == 'visible'), 0)
    for view in book.findall('.//{' + S + '}workbookView'):
        view.set('activeTab', str(first))
        view.set('firstSheet', str(first))
    parts[book_path] = xml(book, parts[book_path])
    recalculate(parts)
    result = packed(parts)
    origins = read_sheet_origins(content) if renames else {}
    return write_sheet_origins(result, {renames.get(name, name): origin for name, origin in origins.items()}) if origins else result


def _default_styles_xml():
    return (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        b'<fonts count="1"><font/></fonts>'
        b'<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
        b'<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
        b'<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        b'<cellXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/></cellXfs>'
        b'<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
        b'</styleSheet>'
    )


def _styles(target, source):
    """Deduplicate style definitions, then remap all style indices."""
    empty = {'numFmtId': {}, 'fontId': {}, 'fillId': {}, 'borderId': {}, 'xfId': {}, 'cell': {}, 'dxf': {}, 'table_style': {}}
    source_styles_key = _part_key(source, 'xl/styles.xml')
    if source_styles_key not in source:
        return empty
    target_styles_key = _part_key(target, 'xl/styles.xml')
    target_original = target.get(target_styles_key)
    target_root = ET.fromstring(target_original or _default_styles_xml())
    source_root = ET.fromstring(source[source_styles_key])
    maps = {}
    def group(root, name):
        element = root.find('{' + S + '}' + name)
        if element is None:
            element = ET.SubElement(root, '{' + S + '}' + name)
        return element
    def append_unique(name, transform=lambda value: None):
        dest, src = group(target_root, name), group(source_root, name)
        lookup = {ET.tostring(item): index for index, item in enumerate(dest)}
        mapping = {}
        for index, item in enumerate(src):
            item = deepcopy(item)
            transform(item)
            key = ET.tostring(item)
            if key not in lookup:
                lookup[key] = len(dest)
                dest.append(item)
            mapping[index] = lookup[key]
        dest.set('count', str(len(dest)))
        return mapping
    dest_formats = group(target_root, 'numFmts')
    format_codes = {}
    for item in dest_formats:
        code = item.get('formatCode')
        fmt_id = item.get('numFmtId')
        if code is not None and fmt_id is not None and fmt_id.isdigit():
            format_codes[code] = int(fmt_id)
    next_id = max([163] + list(format_codes.values())) + 1
    maps['numFmtId'] = {}
    for item in group(source_root, 'numFmts'):
        code = item.get('formatCode')
        fmt_id = item.get('numFmtId')
        if code is None or not fmt_id or not fmt_id.isdigit():
            continue
        if code not in format_codes:
            copy = deepcopy(item)
            copy.set('numFmtId', str(next_id))
            dest_formats.append(copy)
            format_codes[code] = next_id
            next_id += 1
        maps['numFmtId'][int(fmt_id)] = format_codes[code]
    dest_formats.set('count', str(len(dest_formats)))
    # Imported themes can differ. Resolve their theme colors before combining
    # styles, leaving the original target workbook's theme untouched.
    colors = []
    if 'xl/theme/theme1.xml' in source:
        theme = ET.fromstring(source['xl/theme/theme1.xml'])
        ns = '{http://schemas.openxmlformats.org/drawingml/2006/main}'
        scheme = theme.find('.//' + ns + 'clrScheme')
        if scheme is not None:
            values = {item.tag.split('}')[-1]: next(iter(item)).get('lastClr') or next(iter(item)).get('val') for item in scheme if len(item)}
            colors = [values.get(key) for key in ('lt1', 'dk1', 'lt2', 'dk2', 'accent1', 'accent2', 'accent3', 'accent4', 'accent5', 'accent6', 'hlink', 'folHlink')]
    def theme_colors(element):
        for color in element.iter():
            if 'theme' in color.attrib:
                try:
                    index = int(color.get('theme'))
                except (TypeError, ValueError):
                    continue
                if 0 <= index < len(colors) and colors[index]:
                    color.attrib.pop('theme')
                    color.set('rgb', 'FF' + colors[index])
    for name, attribute in [('fonts', 'fontId'), ('fills', 'fillId'), ('borders', 'borderId')]:
        maps[attribute] = append_unique(name, theme_colors)
    def remap_style(item):
        for attribute in ('fontId', 'fillId', 'borderId', 'numFmtId', 'xfId'):
            if attribute in item.attrib and attribute in maps:
                raw_val = item.get(attribute)
                if raw_val and raw_val.lstrip('-').isdigit():
                    value = int(raw_val)
                    item.set(attribute, str(maps[attribute].get(value, value)))
    maps['xfId'] = append_unique('cellStyleXfs', remap_style)
    maps['cell'] = append_unique('cellXfs', remap_style)
    maps['dxf'] = append_unique('dxfs', theme_colors)
    maps['table_style'] = {}
    styles = group(target_root, 'tableStyles')
    names = {item.get('name') for item in styles}
    for item in group(source_root, 'tableStyles'):
        copy = deepcopy(item)
        for child in copy.iter():
            dxf_raw = child.get('dxfId')
            if dxf_raw is not None and dxf_raw.lstrip('-').isdigit():
                child.set('dxfId', str(maps['dxf'].get(int(dxf_raw), 0)))
        old = copy.get('name') or 'TableStyle'
        name, index = old, 2
        while name in names:
            name = f'{old}_{index}'
            index += 1
        copy.set('name', name)
        names.add(name)
        styles.append(copy)
        maps['table_style'][old] = name
    styles.set('count', str(len(styles)))
    # Standard element order is significant to spreadsheet applications.
    order = ['numFmts', 'fonts', 'fills', 'borders', 'cellStyleXfs', 'cellXfs', 'cellStyles', 'dxfs', 'tableStyles', 'colors', 'extLst']
    target_root[:] = sorted(target_root, key=lambda item: order.index(item.tag.split('}')[-1]) if item.tag.split('}')[-1] in order else len(order))
    target[target_styles_key] = xml(target_root, target_original)
    return maps


def workbook_epoch(book):
    properties = book.find('{' + S + '}workbookPr')
    return MAC_EPOCH if properties is not None and properties.get('date1904') in ('1', 'true') else WINDOWS_EPOCH


def append_sheet(content, addition, source_name, requested=None):
    target, source = package(content), package(addition)
    target_by_lower = {name.lower(): name for name in target}
    source_by_lower = {name.lower(): name for name in source}
    target_book_key = target_by_lower.get('xl/workbook.xml', 'xl/workbook.xml')
    source_book_key = source_by_lower.get('xl/workbook.xml', 'xl/workbook.xml')
    book = ET.fromstring(target[target_book_key])
    sheets = book.find('{' + S + '}sheets')
    title = unique_name([item.get('name') for item in sheets], requested or source_name)
    source_book = ET.fromstring(source[source_book_key])
    source_sheet = next((item for item in source_book.find('{' + S + '}sheets') if item.get('name') == source_name), None)
    if source_sheet is None:
        raise ValidationError('La hoja seleccionada no existe en el Excel.')
    source_rels_name = source_by_lower.get('xl/_rels/workbook.xml.rels', 'xl/_rels/workbook.xml.rels')
    source_rels = ET.fromstring(source[source_rels_name])
    relation = next((item for item in source_rels if item.get('Id') == source_sheet.get('{' + R + '}id')), None)
    if relation is None:
        raise ValidationError('La hoja seleccionada no existe en el Excel.')
    source_target = resolve('xl/workbook.xml', (relation.get('Target') or '').replace('\\', '/'))
    source_part = source_by_lower.get(source_target.lower(), source_target)
    style_map = _styles(target, source)
    source_epoch, target_epoch = workbook_epoch(source_book), workbook_epoch(book)
    date_styles = set()
    source_styles_key = source_by_lower.get('xl/styles.xml')
    if source_epoch != target_epoch and source_styles_key:
        styles = ET.fromstring(source[source_styles_key])
        formats = {**BUILTIN_FORMATS, **{int(item.get('numFmtId')): item.get('formatCode')
                   for item in styles.findall(f'{{{S}}}numFmts/{{{S}}}numFmt') if item.get('numFmtId', '').isdigit()}}
        cell_xfs = styles.find('{' + S + '}cellXfs')
        if cell_xfs is not None:
            date_styles = {index for index, style in enumerate(cell_xfs)
                           if is_datetime(formats.get(int(style.get('numFmtId', 0)), '').lower()) in ('date', 'datetime')}
    shared = []
    source_shared_key = source_by_lower.get('xl/sharedstrings.xml')
    if source_shared_key:
        shared = list(ET.fromstring(source[source_shared_key]))
    source_types_key = source_by_lower.get('[content_types].xml', '[Content_Types].xml')
    target_types_key = target_by_lower.get('[content_types].xml', '[Content_Types].xml')
    source_types = ET.fromstring(source[source_types_key])
    types = ET.fromstring(target[target_types_key])
    overrides = {item.get('PartName').lstrip('/'): item.get('ContentType') for item in source_types if item.tag.endswith('Override')}
    defaults = {item.get('Extension'): item.get('ContentType') for item in types if item.tag.endswith('Default')}
    for item in source_types:
        if item.tag.endswith('Default') and item.get('Extension') not in defaults:
            types.append(deepcopy(item))
            defaults[item.get('Extension')] = item.get('ContentType')
    token = uuid4().hex[:12]
    existing_tables = [ET.fromstring(payload) for name, payload in target.items() if name.startswith('xl/tables/') and name.endswith('.xml')]
    table_id = max([0] + [int(item.get('id', '0')) for item in existing_tables]) + 1
    table_names = set()
    for item in existing_tables:
        for attr in ('displayName', 'name'):
            if item.get(attr):
                table_names.add(item.get(attr).casefold())
    table_map = {}
    for name, payload in source.items():
        if name.startswith('xl/tables/') and name.endswith('.xml'):
            table = ET.fromstring(payload)
            old = table.get('displayName') or table.get('name') or f'Tabla_{table_id}'
            new = old if old.casefold() not in table_names else old + '_' + token
            table_names.add(new.casefold())
            table_map[old] = (new, table_id)
            table_id += 1
    mapping = {}
    rewrite = formula_rewriter({source_name: title}, {old: new for old, (new, _) in table_map.items()})
    def clone(part):
        if part in mapping:
            return mapping[part]
        stem, ext = posixpath.splitext(posixpath.basename(part))
        new = posixpath.join(posixpath.dirname(part), f'{stem}_{token}{ext}')
        mapping[part] = new
        data = source[part]
        if ext.lower() == '.xml':
            root = ET.fromstring(data)
            if root.tag == '{' + S + '}table':
                lookup = root.get('displayName') or root.get('name')
                if lookup in table_map:
                    name, identifier = table_map[lookup]
                    root.set('displayName', name)
                    root.set('name', name)
                    root.set('id', str(identifier))
            for item in root.iter():
                if item.tag == '{' + S + '}c':
                    raw_style = item.get('s', '0')
                    source_style = int(raw_style) if raw_style.lstrip('-').isdigit() else 0
                    mapped_style = style_map['cell'].get(source_style, 0)
                    if item.get('s') is not None or mapped_style:
                        item.set('s', str(mapped_style))
                    if source_style in date_styles and item.get('t', 'n') == 'n':
                        value = item.find('{' + S + '}v')
                        if value is not None and value.text:
                            try:
                                serial = from_excel(float(value.text), source_epoch)
                                value.text = str(to_excel(serial, target_epoch))
                            except (ValueError, OverflowError, TypeError):
                                pass
                    if item.get('t') == 's':
                        value = item.find('{' + S + '}v')
                        idx = int(value.text) if value is not None and value.text and value.text.strip().isdigit() else -1
                        if 0 <= idx < len(shared):
                            string = deepcopy(shared[idx])
                            string.tag = '{' + S + '}is'
                            item.remove(value)
                            item.append(string)
                            item.set('t', 'inlineStr')
                        else:
                            item.attrib.pop('t', None)
                            if value is not None:
                                item.remove(value)
                if item.tag == '{' + S + '}row':
                    if 'level' in item.attrib and 'outlineLevel' not in item.attrib:
                        item.set('outlineLevel', item.get('level'))
                    item.attrib.pop('level', None)
                    if item.get('s') is not None and item.get('s').lstrip('-').isdigit():
                        item.set('s', str(style_map['cell'].get(int(item.get('s')), 0)))
                if item.tag == '{' + S + '}col':
                    if 'level' in item.attrib and 'outlineLevel' not in item.attrib:
                        item.set('outlineLevel', item.get('level'))
                    item.attrib.pop('level', None)
                    if item.get('style') is not None and item.get('style').lstrip('-').isdigit():
                        item.set('style', str(style_map['cell'].get(int(item.get('style')), 0)))
                for attribute, value in list(item.attrib.items()):
                    if attribute.lower().endswith('dxfid') and value.lstrip('-').isdigit():
                        item.set(attribute, str(style_map['dxf'].get(int(value), 0)))
                if item.tag == '{' + S + '}tableStyleInfo' and item.get('name') in style_map['table_style']:
                    item.set('name', style_map['table_style'][item.get('name')])
                local = item.tag.split('}')[-1]
                if local in ('f', 'formula', 'formula1', 'formula2', 'calculatedColumnFormula', 'totalsRowFormula') and item.text:
                    item.text = rewrite(item.text)
                if local == 'hyperlink' and item.get('location'):
                    item.set('location', rewrite(item.get('location')))
            data = xml(root, source[part])
        target[new] = data
        if part in overrides:
            ET.SubElement(types, '{' + CT + '}Override', {'PartName': '/' + new, 'ContentType': overrides[part]})
        relationships = source_by_lower.get(relpath(part).lower())
        if relationships:
            relations = ET.fromstring(source[relationships])
            for child in list(relations):
                if child.get('TargetMode') == 'External':
                    continue
                destination_raw = resolve(part, (child.get('Target') or '').replace('\\', '/'))
                destination = source_by_lower.get(destination_raw.lower())
                if not destination:
                    raise ValidationError('El Excel contiene una referencia de archivo incompleta.')
                # Drawings, images, chart styles, printer settings, etc. travel
                # with the sheet. Styles/shared strings are handled separately.
                child.set('Target', posixpath.relpath(clone(destination), posixpath.dirname(new)))
            target[relpath(new)] = xml(relations)
        return new
    new_part = clone(source_part)
    target_rels_key = target_by_lower.get('xl/_rels/workbook.xml.rels', 'xl/_rels/workbook.xml.rels')
    relations = ET.fromstring(target[target_rels_key])
    ids = {item.get('Id') for item in relations}
    number = 1
    while f'rId{number}' in ids:
        number += 1
    relation_id = f'rId{number}'
    ET.SubElement(relations, '{' + P + '}Relationship', {'Id': relation_id, 'Type': R + '/worksheet', 'Target': posixpath.relpath(new_part, 'xl')})
    next_id = max([0] + [int(item.get('sheetId')) for item in sheets]) + 1
    ET.SubElement(sheets, '{' + S + '}sheet', {'name': title, 'sheetId': str(next_id), '{' + R + '}id': relation_id})
    # Preserve names used by the copied sheet without overriding the target workbook's names.
    definitions = source_book.find('{' + S + '}definedNames')
    source_index = list(source_book.find('{' + S + '}sheets')).index(source_sheet)
    if definitions is not None:
        dest = book.find('{' + S + '}definedNames')
        if dest is None:
            dest = ET.Element('{' + S + '}definedNames')
            index = list(book).index(book.find('{' + S + '}calcPr')) if book.find('{' + S + '}calcPr') is not None else len(book)
            book.insert(index, dest)
        scope = str(source_index)
        local_names = {item.get('name', '').casefold() for item in definitions if item.get('localSheetId') == scope}
        for item in definitions:
            item_scope = item.get('localSheetId')
            if item_scope == scope or (item_scope is None and source_index == 0 and item.get('name', '').casefold() not in local_names):
                copied = deepcopy(item)
                copied.set('localSheetId', str(len(sheets) - 1))
                if copied.text:
                    copied.text = rewrite(copied.text)
                dest.append(copied)
    target[target_book_key] = xml(book, target[target_book_key])
    target[target_rels_key] = xml(relations)
    target[target_types_key] = xml(types)
    recalculate(target)
    return packed(target), title


def remove_sheet(content, name):
    parts = package(content)
    by_lower = {k.lower(): k for k in parts}
    book_key = by_lower.get('xl/workbook.xml', 'xl/workbook.xml')
    rels_key = by_lower.get('xl/_rels/workbook.xml.rels', 'xl/_rels/workbook.xml.rels')
    types_key = by_lower.get('[content_types].xml', '[Content_Types].xml')
    book = ET.fromstring(parts[book_key])
    sheets = book.find('{' + S + '}sheets')
    selected = next((item for item in sheets if item.get('name') == name), None)
    if selected is None or len(sheets) == 1:
        raise ValidationError('El libro debe conservar al menos una hoja.')
    index = list(sheets).index(selected)
    relation_id = selected.get('{' + R + '}id')
    relations = ET.fromstring(parts[rels_key])
    sheets.remove(selected)
    for item in list(relations):
        if item.get('Id') == relation_id:
            relations.remove(item)
    names = book.find('{' + S + '}definedNames')
    if names is not None:
        for item in list(names):
            local = item.get('localSheetId')
            if local == str(index):
                names.remove(item)
            elif local is not None and int(local) > index:
                item.set('localSheetId', str(int(local) - 1))
    for view in book.findall('.//{' + S + '}workbookView'):
        view.set('activeTab', '0')
        view.set('firstSheet', '0')
    sheets[0].set('state', 'visible')
    parts[book_key] = xml(book, parts[book_key])
    parts[rels_key] = xml(relations)
    recalculate(parts)
    # Remove parts no longer reachable from the package root; this includes
    # the removed sheet's image/chart data and stale content-type entries.
    by_lower = {k.lower(): k for k in parts}
    keep, pending = {types_key}, ['']
    while pending:
        part = pending.pop()
        if part:
            if part in keep:
                continue
            keep.add(part)
        rel_candidate = relpath(part) if part else '_rels/.rels'
        path = by_lower.get(rel_candidate.lower())
        if path and path in parts:
            keep.add(path)
            for item in ET.fromstring(parts[path]):
                if item.get('TargetMode') != 'External':
                    dest_raw = resolve(part, (item.get('Target') or '').replace('\\', '/'))
                    dest = by_lower.get(dest_raw.lower())
                    if dest and dest in parts:
                        pending.append(dest)
    keep_lower = {k.lower() for k in keep}
    types = ET.fromstring(parts[types_key])
    for item in list(types):
        if item.tag.endswith('Override') and item.get('PartName', '').lstrip('/').lower() not in keep_lower:
            types.remove(item)
    parts[types_key] = xml(types)
    return packed({part_name: payload for part_name, payload in parts.items() if part_name in keep})


_SHEET_REV_LOCK = Lock()
_SHEET_REV_CACHE = OrderedDict()
_MAX_SHEET_REV_CACHE = 64


def sheet_revisions_bytes(content):
    """Return deterministic {sheet_name: sha256_hex} per worksheet without modifying the XLSX."""
    raw = bytes(content or b'')
    if not raw:
        return {}
    wb_digest = hashlib.sha256(raw).hexdigest()
    with _SHEET_REV_LOCK:
        cached = _SHEET_REV_CACHE.get(wb_digest)
        if cached is not None:
            _SHEET_REV_CACHE.move_to_end(wb_digest)
            return dict(cached)

    with ZipFile(BytesIO(raw)) as archive:
        names_list = archive.namelist()
        by_lower = {item.lower(): item for item in names_list}
        wb_member = by_lower.get('xl/workbook.xml', 'xl/workbook.xml')
        rels_member = by_lower.get('xl/_rels/workbook.xml.rels', 'xl/_rels/workbook.xml.rels')
        book_root = ET.fromstring(archive.read(wb_member))
        rels_root = ET.fromstring(archive.read(rels_member))
        rel_targets = {
            item.get('Id'): resolve('xl/workbook.xml', (item.get('Target') or '').replace('\\', '/'))
            for item in rels_root
            if item.get('TargetMode') != 'External'
        }

        styles_raw = archive.read(by_lower['xl/styles.xml']) if 'xl/styles.xml' in by_lower else b''
        theme_raw = archive.read(by_lower['xl/theme/theme1.xml']) if 'xl/theme/theme1.xml' in by_lower else b''
        strings_raw = archive.read(by_lower['xl/sharedStrings.xml'.lower()]) if 'xl/sharedstrings.xml' in by_lower else b''
        theme_digest = hashlib.sha256(theme_raw).digest() if theme_raw else b''

        fonts = fills = borders = style_xfs = cell_xfs = dxfs = ()
        num_fmts = {}
        if styles_raw:
            styles_root = ET.fromstring(styles_raw)
            def _el_bytes(group):
                node = styles_root.find('{' + S + '}' + group)
                return tuple(ET.tostring(child, encoding='utf-8') for child in node) if node is not None else ()
            fonts = _el_bytes('fonts')
            fills = _el_bytes('fills')
            borders = _el_bytes('borders')
            style_xfs = _el_bytes('cellStyleXfs')
            cell_xfs = []
            xfs_node = styles_root.find('{' + S + '}cellXfs')
            if xfs_node is not None:
                for child in xfs_node:
                    cell_xfs.append((child, ET.tostring(child, encoding='utf-8')))
            dxfs = _el_bytes('dxfs')
            fmts_node = styles_root.find('{' + S + '}numFmts')
            if fmts_node is not None:
                for child in fmts_node:
                    fid = child.get('numFmtId')
                    if fid is not None:
                        num_fmts[fid] = ET.tostring(child, encoding='utf-8')

        shared_strings = ()
        if strings_raw:
            sst_root = ET.fromstring(strings_raw)
            shared_strings = tuple(ET.tostring(item, encoding='utf-8') for item in sst_root)

        part_hashes = {}
        def _graph_digest(part, seen):
            if not part or part in seen:
                return b''
            seen.add(part)
            actual = by_lower.get(part.lower(), part)
            if actual not in archive.namelist():
                return b''
            digest = part_hashes.get(actual)
            if digest is None:
                digest = hashlib.sha256(archive.read(actual)).digest()
                part_hashes[actual] = digest
            rp = by_lower.get(relpath(actual).lower())
            if not rp:
                return digest
            h = hashlib.sha256()
            h.update(digest)
            for rel in ET.fromstring(archive.read(rp)):
                if rel.get('TargetMode') == 'External':
                    h.update((rel.get('Type', '') + ':' + (rel.get('Target') or '')).encode())
                else:
                    dest = resolve(actual, (rel.get('Target') or '').replace('\\', '/'))
                    h.update((rel.get('Type', '') + ':').encode())
                    h.update(_graph_digest(dest, seen))
            return h.digest()

        def _safe_int(val):
            try:
                return int(val) if val is not None else None
            except (TypeError, ValueError):
                return None

        revisions = {}
        sheets_node = book_root.find('{' + S + '}sheets')
        for sheet_el in (sheets_node if sheets_node is not None else ()):
            name = sheet_el.get('name') or ''
            rid = sheet_el.get('{' + R + '}id') or ''
            target_part = rel_targets.get(rid, '')
            actual_ws = by_lower.get(target_part.lower(), target_part)
            h = hashlib.sha256()
            h.update((sheet_el.get('state', 'visible') + '|').encode())
            h.update(theme_digest)
            h.update(b'|')
            h.update(_graph_digest(actual_ws, set()))
            if actual_ws in archive.namelist():
                ws_root = ET.fromstring(archive.read(actual_ws))
                used_xfs = set()
                used_dxfs = set()
                used_strs = set()
                for el in ws_root.iter():
                    local = el.tag.split('}')[-1]
                    if local in ('c', 'row', 'col'):
                        idx = _safe_int(el.get('s', el.get('style')))
                        if idx is not None and idx >= 0:
                            used_xfs.add(idx)
                    if local == 'c' and el.get('t') == 's':
                        v_el = el.find('{' + S + '}v')
                        sidx = _safe_int(v_el.text if v_el is not None else None)
                        if sidx is not None and 0 <= sidx < len(shared_strings):
                            used_strs.add(sidx)
                    dxf = _safe_int(el.get('dxfId'))
                    if dxf is not None and dxf >= 0:
                        used_dxfs.add(dxf)
                for idx in sorted(used_xfs):
                    if 0 <= idx < len(cell_xfs):
                        xf_el, xf_bytes = cell_xfs[idx]
                        h.update(b'|xf:')
                        h.update(xf_bytes)
                        for attr, table in (('fontId', fonts), ('fillId', fills), ('borderId', borders), ('xfId', style_xfs)):
                            gid = _safe_int(xf_el.get(attr))
                            if gid is not None and 0 <= gid < len(table):
                                h.update(table[gid])
                        nf_id = xf_el.get('numFmtId')
                        if nf_id in num_fmts:
                            h.update(num_fmts[nf_id])
                for idx in sorted(used_dxfs):
                    if 0 <= idx < len(dxfs):
                        h.update(b'|dxf:')
                        h.update(dxfs[idx])
                for idx in sorted(used_strs):
                    h.update(b'|s:')
                    h.update(shared_strings[idx])
            revisions[name] = h.hexdigest()

    with _SHEET_REV_LOCK:
        _SHEET_REV_CACHE[wb_digest] = dict(revisions)
        while len(_SHEET_REV_CACHE) > _MAX_SHEET_REV_CACHE:
            _SHEET_REV_CACHE.popitem(last=False)
    return revisions


def sheet_revisions_for_document(document):
    """Compute/cache per-sheet hashes for a WorkbookDocument without unnecessary reads."""
    if document is None:
        return {}
    ref = document.__dict__.get('content')
    if isinstance(ref, str) and ref:
        stem = posixpath.splitext(posixpath.basename(ref))[0]
        if len(stem) == 64:
            with _SHEET_REV_LOCK:
                cached = _SHEET_REV_CACHE.get(stem)
                if cached is not None:
                    _SHEET_REV_CACHE.move_to_end(stem)
                    return dict(cached)
    try:
        return sheet_revisions_bytes(document.content)
    except (OSError, ValidationError, BadZipFile, KeyError, ET.ParseError, ValueError):
        return {}


def strip_project_manifest(content):
    """Remove any embedded customXml/reloncavi-project envelope from a merged XLSX."""
    part = 'customXml/reloncavi-project.xml'
    rels = 'xl/_rels/workbook.xml.rels'
    parts = package(content)
    if part not in parts and rels not in parts:
        return bytes(content)
    changed = False
    if part in parts:
        parts.pop(part, None)
        changed = True
    if rels in parts:
        relations = ET.fromstring(parts[rels])
        for rel in list(relations):
            target = (rel.get('Target') or '').replace('\\', '/')
            if 'reloncavi-project.xml' in target:
                relations.remove(rel)
                changed = True
        if changed:
            parts[rels] = xml(relations)
    if '[Content_Types].xml' in parts:
        types = ET.fromstring(parts['[Content_Types].xml'])
        for item in list(types):
            if item.tag.endswith('Override') and (item.get('PartName') or '').lstrip('/') == part:
                types.remove(item)
                changed = True
        if changed:
            parts['[Content_Types].xml'] = xml(types)
    return packed(parts) if changed else bytes(content)


def merge_sheet_delta(base_content, delta_content=b'', *, deleted_sheets=(), sheet_order=(), sheet_origins=None):
    """Replace or add changed sheets from a subset delta XLSX and remove deleted sheets safely."""
    working = bytes(base_content)
    working_names = sheet_names(working)
    delta_names = sheet_names(delta_content) if delta_content else []
    renames = {}

    for name in delta_names:
        if name in working_names:
            temp_name = unique_name(working_names, f'__upd_{uuid4().hex[:6]}')
            working, inserted = append_sheet(working, delta_content, name, requested=temp_name)
            working = remove_sheet(working, name)
            renames[inserted] = name
            working_names = [inserted if item == name else item for item in working_names]
        else:
            working, inserted = append_sheet(working, delta_content, name, requested=name)
            working_names = sheet_names(working)
            if inserted != name and name not in working_names:
                renames[inserted] = name

    current_after_add = sheet_names(working)
    for dead in (deleted_sheets or ()):
        if dead in current_after_add and len(sheet_names(working)) > 1:
            working = remove_sheet(working, dead)

    current_names = sheet_names(working)
    if sheet_order:
        inverse = {final: current for current, final in renames.items()}
        expected_order = [inverse.get(final, final) for final in sheet_order]
        if len(expected_order) != len(current_names) or set(expected_order) != set(current_names):
            raise ValidationError('El orden resultante de hojas no coincide con la versión de la nube.')
        working = arrange_sheets(working, renames, expected_order)
    elif renames:
        working = arrange_sheets(working, renames, current_names)

    working = strip_project_manifest(working)
    if sheet_origins is not None:
        cleaned_origins = {k: v for k, v in sheet_origins.items() if v}
        working = write_sheet_origins(working, cleaned_origins)
    return working
