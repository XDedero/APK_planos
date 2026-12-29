"""Convert legacy .xls (BIFF8 and Excel 2003 XML) workbooks to static .xlsx.

Preserves 4-sided cell borders, fonts, fills, alignments, number formats,
merged cells, row/column dimensions, embedded images and charts, while
emitting only cached/static cell values without live formulas.
"""

import base64
from copy import copy
from datetime import date, datetime, time, timedelta
from io import BytesIO
import math
import posixpath
import re
import struct
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape
from zipfile import ZipFile, ZIP_DEFLATED

from defusedxml import ElementTree as SafeET
from django.conf import settings
from django.core.exceptions import ValidationError
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.drawing.image import Image as OpenpyxlImage
from openpyxl.drawing.spreadsheet_drawing import AnchorMarker, TwoCellAnchor
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from PIL import Image as PillowImage
import xlrd

OLE_SIGNATURE = b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'
MAX_XLS_ROWS = 50_000
MAX_XLS_COLUMNS = 500
MAX_XLS_STYLED_CELLS = 250_000

BIFF_BORDER_STYLES = {
    0: None,
    1: 'thin',
    2: 'medium',
    3: 'dashed',
    4: 'dotted',
    5: 'thick',
    6: 'double',
    7: 'hair',
    8: 'mediumDashed',
    9: 'dashDot',
    10: 'mediumDashDot',
    11: 'dashDotDot',
    12: 'mediumDashDotDot',
    13: 'slantDashDot',
}

BIFF_HORIZONTAL_ALIGN = {
    0: 'general',
    1: 'left',
    2: 'center',
    3: 'right',
    4: 'fill',
    5: 'justify',
    6: 'centerContinuous',
    7: 'distributed',
}

BIFF_VERTICAL_ALIGN = {
    0: 'top',
    1: 'center',
    2: 'bottom',
    3: 'justify',
    4: 'distributed',
}

INVALID_XLS_ERROR = 'El archivo no es una planilla .xls válida o está protegido con contraseña.'

NS_C = 'http://schemas.openxmlformats.org/drawingml/2006/chart'
NS_A = 'http://schemas.openxmlformats.org/drawingml/2006/main'
NS_R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
NS_XDR = 'http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing'
NS_S = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
NS_REL = 'http://schemas.openxmlformats.org/package/2006/relationships'
NS_CT = 'http://schemas.openxmlformats.org/package/2006/content-types'


def _is_spreadsheetml(raw):
    if len(raw) < 16:
        return False
    encoding = 'utf-16-le' if raw[:2] == b'\xff\xfe' else 'utf-16-be' if raw[:2] == b'\xfe\xff' else 'utf-8'
    try:
        header = raw[:8192].decode(encoding, errors='ignore')
    except Exception:
        return False
    return bool(re.search(r'<(?:[\w.-]+:)?Workbook\b[^>]*\burn:schemas-microsoft-com:office:spreadsheet\b', header))


def _is_biff_or_ole(raw):
    if raw.startswith(OLE_SIGNATURE):
        return True
    return len(raw) >= 4 and raw[0] == 0x09 and raw[1] in (0, 2, 4, 8)


def _color_hex(book, colour_index, *, default=None):
    if colour_index in (None, 64, 65, 0x7FFF):
        return default
    rgb = book.colour_map.get(colour_index)
    if not rgb or len(rgb) != 3:
        return default
    return f'{rgb[0]:02X}{rgb[1]:02X}{rgb[2]:02X}'


def _side(style_code, colour_index, book):
    style = BIFF_BORDER_STYLES.get(style_code)
    if not style:
        return Side()
    color = _color_hex(book, colour_index, default='000000')
    return Side(style=style, color=color)


def _xf_styles(book):
    cache = {}
    for xf_index, xf in enumerate(getattr(book, 'xf_list', ())):
        font_src = book.font_list[xf.font_index] if xf.font_index < len(book.font_list) else None
        if font_src:
            font_color = _color_hex(book, font_src.colour_index)
            font = Font(
                name=font_src.name or 'Arial',
                size=(font_src.height / 20.0) if font_src.height else 10,
                bold=bool(font_src.bold or font_src.weight >= 700),
                italic=bool(font_src.italic),
                underline='single' if font_src.underlined else None,
                strike=bool(font_src.struck_out),
                color=font_color,
            )
        else:
            font = Font()

        bg = xf.background
        fill = PatternFill()
        if bg.fill_pattern == 1:
            bg_hex = _color_hex(book, bg.pattern_colour_index)
            if bg_hex:
                fill = PatternFill(fill_type='solid', fgColor=bg_hex)

        brd = xf.border
        border = Border(
            top=_side(brd.top_line_style, brd.top_colour_index, book),
            right=_side(brd.right_line_style, brd.right_colour_index, book),
            bottom=_side(brd.bottom_line_style, brd.bottom_colour_index, book),
            left=_side(brd.left_line_style, brd.left_colour_index, book),
        )

        aln = xf.alignment
        rot = aln.rotation or 0
        if 90 < rot <= 180:
            rot = rot  # openpyxl accepts 0..180 and 255
        elif rot > 180 and rot != 255:
            rot = 0
        alignment = Alignment(
            horizontal=BIFF_HORIZONTAL_ALIGN.get(aln.hor_align, 'general'),
            vertical=BIFF_VERTICAL_ALIGN.get(aln.vert_align, 'bottom'),
            wrap_text=bool(aln.text_wrapped),
            shrink_to_fit=bool(aln.shrink_to_fit),
            indent=max(0, int(aln.indent_level or 0)),
            text_rotation=rot,
        )

        fmt = book.format_map.get(xf.format_key)
        number_format = fmt.format_str if fmt and fmt.format_str else 'General'
        has_border = any(
            getattr(border, side).style is not None for side in ('top', 'right', 'bottom', 'left')
        )
        has_fill = fill.fill_type is not None
        cache[xf_index] = (font, fill, border, alignment, number_format, has_border, has_fill)
    return cache


def _apply_cached_style(cell, entry):
    font, fill, border, alignment, number_format, has_border, has_fill = entry
    cell.font = copy(font)
    if has_fill:
        cell.fill = copy(fill)
    if has_border:
        cell.border = copy(border)
    cell.alignment = copy(alignment)
    if number_format:
        cell.number_format = number_format


def _xlrd_cell_value(cell_type, value, datemode):
    if cell_type in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
        return None, False
    if cell_type == xlrd.XL_CELL_TEXT:
        return ILLEGAL_CHARACTERS_RE.sub('', str(value)), True
    if cell_type == xlrd.XL_CELL_NUMBER:
        if isinstance(value, float) and math.isfinite(value) and value.is_integer() and abs(value) < 1e15:
            return int(value), False
        return value, False
    if cell_type == xlrd.XL_CELL_DATE:
        try:
            y, m, d, hh, mm, ss = xlrd.xldate_as_tuple(value, datemode)
            if (y, m, d) == (0, 0, 0):
                return time(hh, mm, ss), False
            dt = xlrd.xldate_as_datetime(value, datemode)
            if hh == 0 and mm == 0 and ss == 0:
                return dt.date(), False
            return dt, False
        except Exception:
            return value, False
    if cell_type == xlrd.XL_CELL_BOOLEAN:
        return bool(value), False
    if cell_type == xlrd.XL_CELL_ERROR:
        return xlrd.error_text_from_code.get(value, '#ERROR!'), True
    return value, False


# ---------------------------------------------------------------------------
# BIFF8 Drawing, Image & Chart Extractor
# ---------------------------------------------------------------------------

def _biff_stream_bytes(raw):
    if not raw.startswith(OLE_SIGNATURE):
        return raw
    try:
        cd = xlrd.compdoc.CompDoc(raw)
        stream = cd.get_named_stream('Workbook')
        if stream is None:
            stream = cd.get_named_stream('Book')
        return stream
    except Exception:
        return None


def _iter_biff_records(stream):
    pos = 0
    total = len(stream)
    while pos + 4 <= total:
        rec_id, rec_len = struct.unpack_from('<HH', stream, pos)
        pos += 4
        if pos + rec_len > total:
            break
        yield pos - 4, rec_id, stream[pos:pos + rec_len]
        pos += rec_len


def _read_biff_unicode(data, offset, *, two_byte_len=True):
    if offset >= len(data):
        return '', offset
    if two_byte_len:
        if offset + 3 > len(data):
            return '', len(data)
        cch, flags = struct.unpack_from('<HB', data, offset)
        offset += 3
    else:
        if offset + 2 > len(data):
            return '', len(data)
        cch, flags = struct.unpack_from('<BB', data, offset)
        offset += 2
    is_utf16 = bool(flags & 0x01)
    has_rich = bool(flags & 0x08)
    has_ext = bool(flags & 0x04)
    rt = 0
    ext = 0
    if has_rich:
        if offset + 2 <= len(data):
            rt = struct.unpack_from('<H', data, offset)[0]
        offset += 2
    if has_ext:
        if offset + 4 <= len(data):
            ext = struct.unpack_from('<I', data, offset)[0]
        offset += 4
    byte_len = cch * (2 if is_utf16 else 1)
    chunk = data[offset:offset + byte_len]
    offset += byte_len + rt * 4 + ext
    text = chunk.decode('utf-16-le' if is_utf16 else 'cp1252', errors='replace')
    return text, min(offset, len(data))


def _extract_blip_image(blip_type, payload):
    if blip_type not in (0xF01D, 0xF01E, 0xF01F, 0xF02A):
        return None
    if blip_type == 0xF01E:
        sig = payload.find(b'\x89PNG\r\n\x1a\n', 0, 64)
        if sig >= 0:
            img_bytes = payload[sig:]
        else:
            img_bytes = payload[17:]
    elif blip_type in (0xF01D, 0xF02A):
        sig = payload.find(b'\xff\xd8\xff', 0, 64)
        if sig >= 0:
            img_bytes = payload[sig:]
        else:
            img_bytes = payload[17:]
    else:
        # DIB -> prepend BITMAPFILEHEADER
        dib = None
        for skip in (17, 33):
            if skip + 40 <= len(payload):
                bi_size = struct.unpack_from('<I', payload, skip)[0]
                if bi_size == 40:
                    dib = payload[skip:]
                    break
        if not dib:
            return None
        bpp = struct.unpack_from('<H', dib, 14)[0]
        clr_used = struct.unpack_from('<I', dib, 32)[0]
        palette_entries = clr_used if clr_used else (1 << bpp if bpp <= 8 else 0)
        offset_bits = 14 + 40 + palette_entries * 4
        bmp_header = b'BM' + struct.pack('<IHHI', 14 + len(dib), 0, 0, offset_bits)
        img_bytes = bmp_header + dib

    try:
        with PillowImage.open(BytesIO(img_bytes)) as img:
            img.verify()
        if blip_type == 0xF01F:
            out = BytesIO()
            with PillowImage.open(BytesIO(img_bytes)) as img:
                img.save(out, format='PNG')
            return out.getvalue()
        return img_bytes
    except Exception:
        return None


def _parse_bstore_images(dgg_bytes):
    images = []
    pos = 0
    total = len(dgg_bytes)
    while pos + 8 <= total:
        ver_inst, rec_type, rec_len = struct.unpack_from('<HHI', dgg_bytes, pos)
        pos += 8
        if (ver_inst & 0x0F) == 0x0F:
            continue
        end = min(total, pos + rec_len)
        if rec_type == 0xF007 and pos + 36 <= end:
            cb_name = dgg_bytes[pos + 33]
            blip_pos = pos + 36 + cb_name
            extracted = None
            if blip_pos + 8 <= end:
                _, blip_type, blip_len = struct.unpack_from('<HHI', dgg_bytes, blip_pos)
                blip_end = min(end, blip_pos + 8 + blip_len)
                extracted = _extract_blip_image(blip_type, dgg_bytes[blip_pos + 8:blip_end])
            images.append(extracted)
        pos = end
    return images


def _parse_msodrawing_chunk(chunk):
    """Parse one MSODRAWING chunk where containers span multiple records."""
    pos = 0
    total = len(chunk)
    anchor = None
    pib = None
    while pos + 8 <= total:
        ver_inst, rec_type, rec_len = struct.unpack_from('<HHI', chunk, pos)
        pos += 8
        if (ver_inst & 0x0F) == 0x0F:
            continue
        end = min(total, pos + rec_len)
        payload = chunk[pos:end]
        if rec_type == 0xF010 and len(payload) >= 18:
            flags, col1, dx1, row1, dy1, col2, dx2, row2, dy2 = struct.unpack_from('<HHHHHHHHH', payload, 0)
            anchor = {
                'flags': flags,
                'col1': col1, 'dx1': dx1, 'row1': row1, 'dy1': dy1,
                'col2': col2, 'dx2': dx2, 'row2': row2, 'dy2': dy2,
            }
        elif rec_type == 0xF00B:
            count = (ver_inst >> 4) & 0x0FFF
            for idx in range(count):
                off = idx * 6
                if off + 6 > len(payload):
                    break
                prop_raw, prop_val = struct.unpack_from('<HI', payload, off)
                if (prop_raw & 0x3FFF) == 0x0104:
                    pib = prop_val
        pos = end
    return anchor, pib


def _parse_obj_type(payload):
    pos = 0
    while pos + 4 <= len(payload):
        ft, cb = struct.unpack_from('<HH', payload, pos)
        pos += 4
        if ft == 0x0000:
            break
        if ft == 0x0015 and pos + 2 <= len(payload):
            return struct.unpack_from('<H', payload, pos)[0]
        pos += cb
    return None


def _biff_rgb(payload, offset=0):
    if offset + 4 > len(payload):
        return None
    r, g, b, _ = struct.unpack_from('<BBBB', payload, offset)
    return f'{r:02X}{g:02X}{b:02X}'


def _decode_rgce_ref(rgce, extern_sheets, default_sheet):
    if not rgce:
        return None
    pos = 0
    total = len(rgce)
    while pos < total:
        ptg = rgce[pos]
        pos += 1
        if ptg in (0x3B, 0x5B, 0x7B) and pos + 10 <= total:
            ixti, rw_first, rw_last, col_first_raw, col_last_raw = struct.unpack_from('<HHHHH', rgce, pos)
            sheet = extern_sheets.get(ixti, default_sheet)
            return (
                sheet,
                rw_first, rw_last,
                col_first_raw & 0x3FFF, col_last_raw & 0x3FFF,
            )
        if ptg in (0x3A, 0x5A, 0x7A) and pos + 6 <= total:
            ixti, rw, col_raw = struct.unpack_from('<HHH', rgce, pos)
            sheet = extern_sheets.get(ixti, default_sheet)
            col = col_raw & 0x3FFF
            return (sheet, rw, rw, col, col)
        if ptg in (0x25, 0x45, 0x65) and pos + 8 <= total:
            rw_first, rw_last, col_first_raw, col_last_raw = struct.unpack_from('<HHHH', rgce, pos)
            return (
                default_sheet,
                rw_first, rw_last,
                col_first_raw & 0x3FFF, col_last_raw & 0x3FFF,
            )
        if ptg in (0x24, 0x44, 0x64) and pos + 4 <= total:
            rw, col_raw = struct.unpack_from('<HH', rgce, pos)
            col = col_raw & 0x3FFF
            return (default_sheet, rw, rw, col, col)
        if ptg == 0x29 and pos + 2 <= total:
            pos += 2
            continue
        break
    return None


def _resolve_ref_values(book, ref, *, numeric=False, as_single=False):
    if not ref:
        return '' if as_single else []
    sheet_name, r1, r2, c1, c2 = ref
    if not sheet_name or sheet_name not in book.sheet_names():
        return '' if as_single else []
    sheet = book.sheet_by_name(sheet_name)
    r2 = min(r2, sheet.nrows - 1)
    c2 = min(c2, sheet.ncols - 1)
    if r2 < r1 or c2 < c1 or (r2 - r1 + 1) * (c2 - c1 + 1) > 10_000:
        return '' if as_single else []
    values = []
    for r in range(r1, r2 + 1):
        for c in range(c1, c2 + 1):
            ctype = sheet.cell_type(r, c)
            val = sheet.cell_value(r, c)
            parsed, _ = _xlrd_cell_value(ctype, val, book.datemode)
            if as_single:
                if parsed is not None and str(parsed) != '':
                    return str(parsed)
                continue
            if numeric:
                if isinstance(parsed, bool) or parsed is None or parsed == '':
                    values.append(None)
                else:
                    try:
                        num = float(parsed)
                        values.append(num if math.isfinite(num) else None)
                    except (TypeError, ValueError):
                        values.append(None)
            else:
                if isinstance(parsed, (date, datetime, time)):
                    values.append(parsed.isoformat())
                elif parsed is None:
                    values.append('')
                else:
                    values.append(str(parsed))
    return '' if as_single else values


def _ref_formula_str(ref):
    if not ref:
        return ''
    sheet_name, r1, r2, c1, c2 = ref
    escaped = "'" + sheet_name.replace("'", "''") + "'"
    start = f'${get_column_letter(c1 + 1)}${r1 + 1}'
    if r1 == r2 and c1 == c2:
        return f'{escaped}!{start}'
    end = f'${get_column_letter(c2 + 1)}${r2 + 1}'
    return f'{escaped}!{start}:{end}'


def _parse_chart_substream(records, start_idx, default_sheet, extern_sheets):
    """Parse a BIFF8 Chart substream (BOF dt=0x0020 .. EOF)."""
    chart_info = {
        'type': 'line',
        'bar_dir': 'col',
        'grouping': 'clustered',
        'title': '',
        'has_legend': False,
        'plot_fill': None,
        'plot_line': None,
        'series': [],
        'val_axis': {},
    }
    depth = 0
    stack = []
    pending_block = None
    expect_plot_frame = False
    current_series = None
    current_df = None
    current_text = None
    current_axis_type = None
    in_plot_frame = False
    first_series_text = ''
    idx = start_idx + 1
    while idx < len(records):
        _, rec_id, payload = records[idx]
        idx += 1
        if rec_id == 0x0809:
            depth += 1
            continue
        if rec_id == 0x000A:  # EOF
            if depth == 0:
                break
            depth -= 1
            continue
        if depth > 0:
            continue

        if rec_id == 0x1033:  # BEGIN
            stack.append(pending_block or 'BLOCK')
            pending_block = None
        elif rec_id == 0x1034:  # END
            ended = stack.pop() if stack else None
            pending_block = None
            if ended == 'SERIES':
                current_series = None
            elif ended == 'DATAFORMAT':
                current_df = None
            elif ended == 'TEXT':
                if current_text and current_text.get('link_obj') == 1 and current_text.get('text'):
                    chart_info['title'] = current_text['text']
                current_text = None
            elif ended == 'AXIS':
                current_axis_type = None
            elif ended == 'PLOT_FRAME':
                in_plot_frame = False
            elif ended == 'PLOTAREA':
                expect_plot_frame = False
        elif rec_id == 0x1015:  # LEGEND
            chart_info['has_legend'] = True
        elif rec_id == 0x1035:  # PLOTAREA
            pending_block = 'PLOTAREA'
            expect_plot_frame = True
        elif rec_id == 0x1032 and expect_plot_frame:  # FRAME inside PLOTAREA
            pending_block = 'PLOT_FRAME'
            in_plot_frame = True
            expect_plot_frame = False
        elif rec_id == 0x1018:  # LINE
            chart_info['type'] = 'line'
            if len(payload) >= 2:
                grbit = struct.unpack_from('<H', payload, 0)[0]
                if grbit & 0x01:
                    chart_info['grouping'] = 'stacked'
                elif grbit & 0x02:
                    chart_info['grouping'] = 'percentStacked'
        elif rec_id == 0x1017:  # BAR
            chart_info['type'] = 'bar'
            if len(payload) >= 6:
                _, _, grbit = struct.unpack_from('<hhH', payload, 0)
                chart_info['bar_dir'] = 'bar' if (grbit & 0x01) else 'col'
                if grbit & 0x04:
                    chart_info['grouping'] = 'percentStacked'
                elif grbit & 0x02:
                    chart_info['grouping'] = 'stacked'
                else:
                    chart_info['grouping'] = 'clustered'
        elif rec_id == 0x1019:  # PIE
            chart_info['type'] = 'pie'
        elif rec_id == 0x101A:  # AREA
            chart_info['type'] = 'area'
        elif rec_id == 0x101B:  # SCATTER
            chart_info['type'] = 'scatter'
        elif rec_id == 0x1003:  # SERIES
            pending_block = 'SERIES'
            current_series = {
                'name': '',
                'name_ref': None,
                'val_ref': None,
                'cat_ref': None,
                'line_color': None,
                'fill_color': None,
                'marker': 'none',
            }
            chart_info['series'].append(current_series)
        elif rec_id == 0x1006 and current_series is not None:  # DATAFORMAT
            pending_block = 'DATAFORMAT'
            xi = struct.unpack_from('<H', payload, 0)[0] if len(payload) >= 2 else 0xFFFF
            current_df = current_series if xi in (0xFFFF, 0) else None
        elif rec_id == 0x1025:  # TEXT
            pending_block = 'TEXT'
            current_text = {'link_obj': None, 'text': ''}
        elif rec_id == 0x1027 and current_text is not None and len(payload) >= 2:  # OBJECTLINK
            current_text['link_obj'] = struct.unpack_from('<H', payload, 0)[0]
        elif rec_id == 0x100D:  # SERIESTEXT
            text, _ = _read_biff_unicode(payload, 2, two_byte_len=False)
            if current_series is not None and not current_series['name']:
                current_series['name'] = text
            elif current_text is not None:
                current_text['text'] = text
            elif not first_series_text:
                first_series_text = text
        elif rec_id == 0x1051 and len(payload) >= 8:  # AI
            link_type, r_type, _, _, cb = struct.unpack_from('<BBHHH', payload, 0)
            ref = _decode_rgce_ref(payload[8:8 + cb], extern_sheets, default_sheet) if r_type == 2 and cb else None
            if current_series is not None:
                if link_type == 0:
                    current_series['name_ref'] = ref
                elif link_type == 1:
                    current_series['val_ref'] = ref
                elif link_type == 2:
                    current_series['cat_ref'] = ref
            elif current_text is not None and current_text.get('link_obj') == 1 and ref:
                current_text['ref'] = ref
        elif rec_id == 0x1007 and len(payload) >= 12:  # LINEFORMAT
            rgb = _biff_rgb(payload, 0)
            lns, we, grbit = struct.unpack_from('<HhH', payload, 4)
            color = None if lns == 5 else rgb
            if current_df is not None:
                current_df['line_color'] = color
            elif in_plot_frame:
                chart_info['plot_line'] = color
        elif rec_id == 0x100A and len(payload) >= 12:  # AREAFORMAT
            rgb = _biff_rgb(payload, 0)
            fls = struct.unpack_from('<H', payload, 8)[0]
            color = None if fls == 0 else rgb
            if current_df is not None:
                current_df['fill_color'] = color
            elif in_plot_frame:
                chart_info['plot_fill'] = color
        elif rec_id == 0x1009 and len(payload) >= 12:  # MARKERFORMAT
            imk = struct.unpack_from('<H', payload, 8)[0]
            if current_df is not None and imk != 0:
                current_df['marker'] = 'circle'
        elif rec_id == 0x101D and len(payload) >= 2:  # AXIS
            pending_block = 'AXIS'
            current_axis_type = struct.unpack_from('<H', payload, 0)[0]
        elif rec_id == 0x101F and current_axis_type == 1 and len(payload) >= 42:  # VALUERANGE
            num_min, num_max, num_major, _, _, grbit = struct.unpack_from('<dddddH', payload, 0)
            if not (grbit & 0x01) and math.isfinite(num_min):
                chart_info['val_axis']['min'] = num_min
            if not (grbit & 0x02) and math.isfinite(num_max):
                chart_info['val_axis']['max'] = num_max
            if not (grbit & 0x04) and math.isfinite(num_major) and num_major > 0:
                chart_info['val_axis']['major'] = num_major

    if not chart_info['title'] and first_series_text:
        chart_info['title'] = first_series_text
    return chart_info, idx


def _build_chart_xml(chart_info, book):
    ctype = chart_info['type']
    parts = [
        f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<c:chartSpace xmlns:c="{NS_C}" xmlns:a="{NS_A}" xmlns:r="{NS_R}">'
        '<c:chart>'
    ]
    if chart_info['title']:
        parts.append(
            f'<c:title><c:tx><c:rich><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>{escape(chart_info["title"])}</a:t></a:r></a:p></c:rich></c:tx><c:overlay val="0"/></c:title>'
        )
    parts.append('<c:plotArea><c:layout/>')

    def cache_xml(tag, values, numeric=False):
        cache_tag = 'c:numCache' if numeric else 'c:strCache'
        items = []
        for idx, val in enumerate(values):
            if val is None:
                continue
            text = f'{val:g}' if numeric else str(val)
            items.append(f'<c:pt idx="{idx}"><c:v>{escape(text)}</c:v></c:pt>')
        return f'<{cache_tag}><c:ptCount val="{len(values)}"/>{"".join(items)}</{cache_tag}>'

    def ref_block(wrapper, ref, values, numeric=False):
        if not ref and not values:
            return ''
        formula = _ref_formula_str(ref)
        ref_tag = 'c:numRef' if numeric else 'c:strRef'
        if formula:
            return f'<{wrapper}><{ref_tag}><c:f>{escape(formula)}</c:f>{cache_xml(ref_tag, values, numeric)}</{ref_tag}></{wrapper}>'
        lit_tag = 'c:numLit' if numeric else 'c:strLit'
        items = ''.join(f'<c:pt idx="{i}"><c:v>{escape(str(v))}</c:v></c:pt>' for i, v in enumerate(values) if v is not None)
        return f'<{wrapper}><{lit_tag}><c:ptCount val="{len(values)}"/>{items}</{lit_tag}></{wrapper}>'

    is_scatter = ctype == 'scatter'
    is_pie = ctype == 'pie'

    if ctype == 'bar':
        parts.append(f'<c:barChart><c:barDir val="{chart_info["bar_dir"]}"/><c:grouping val="{chart_info["grouping"]}"/>')
    elif ctype == 'area':
        parts.append('<c:areaChart><c:grouping val="standard"/>')
    elif ctype == 'pie':
        parts.append('<c:pieChart><c:varyColors val="1"/>')
    elif is_scatter:
        parts.append('<c:scatterChart><c:scatterStyle val="lineMarker"/>')
    else:
        parts.append(f'<c:lineChart><c:grouping val="{chart_info["grouping"]}"/>')

    palette = ['4472C4', 'ED7D31', 'A5A5A5', 'FFC000', '5B9BD5', '70AD47']
    for s_idx, ser in enumerate(chart_info['series']):
        name = ser['name'] or _resolve_ref_values(book, ser['name_ref'], as_single=True) or f'Serie {s_idx + 1}'
        color = ser['fill_color'] or ser['line_color'] or palette[s_idx % len(palette)]
        parts.append(f'<c:ser><c:idx val="{s_idx}"/><c:order val="{s_idx}"/>')
        if ser['name_ref']:
            parts.append(f'<c:tx><c:strRef><c:f>{escape(_ref_formula_str(ser["name_ref"]))}</c:f><c:strCache><c:ptCount val="1"/><c:pt idx="0"><c:v>{escape(name)}</c:v></c:pt></c:strCache></c:strRef></c:tx>')
        else:
            parts.append(f'<c:tx><c:v>{escape(name)}</c:v></c:tx>')

        if ctype in ('bar', 'area'):
            parts.append(f'<c:spPr><a:solidFill><a:srgbClr val="{color}"/></a:solidFill></c:spPr>')
        elif not is_pie:
            parts.append(f'<c:spPr><a:ln w="19050"><a:solidFill><a:srgbClr val="{color}"/></a:solidFill></a:ln></c:spPr>')
            parts.append(f'<c:marker><c:symbol val="{ser["marker"]}"/></c:marker>')

        cat_vals = _resolve_ref_values(book, ser['cat_ref'], numeric=is_scatter)
        val_vals = _resolve_ref_values(book, ser['val_ref'], numeric=True)
        if is_scatter:
            parts.append(ref_block('c:xVal', ser['cat_ref'], cat_vals, numeric=True))
            parts.append(ref_block('c:yVal', ser['val_ref'], val_vals, numeric=True))
        else:
            if ser['cat_ref'] or cat_vals:
                parts.append(ref_block('c:cat', ser['cat_ref'], cat_vals, numeric=False))
            parts.append(ref_block('c:val', ser['val_ref'], val_vals, numeric=True))
        parts.append('</c:ser>')

    if not is_pie:
        parts.append('<c:axId val="1"/><c:axId val="2"/>')
    if ctype == 'bar':
        parts.append('</c:barChart>')
    elif ctype == 'area':
        parts.append('</c:areaChart>')
    elif ctype == 'pie':
        parts.append('</c:pieChart>')
    elif is_scatter:
        parts.append('</c:scatterChart>')
    else:
        parts.append('</c:lineChart>')

    if not is_pie:
        ax_tag = 'c:valAx' if is_scatter else 'c:catAx'
        parts.append(f'<{ax_tag}><c:axId val="1"/><c:scaling><c:orientation val="minMax"/></c:scaling><c:axPos val="b"/><c:crossAx val="2"/></{ax_tag}>')
        va = chart_info['val_axis']
        scaling = '<c:orientation val="minMax"/>'
        if 'min' in va:
            scaling += f'<c:min val="{va["min"]:g}"/>'
        if 'max' in va:
            scaling += f'<c:max val="{va["max"]:g}"/>'
        major = f'<c:majorUnit val="{va["major"]:g}"/>' if 'major' in va else ''
        parts.append(f'<c:valAx><c:axId val="2"/><c:scaling>{scaling}</c:scaling><c:axPos val="l"/><c:majorGridlines/>{major}<c:crossAx val="1"/></c:valAx>')

    if chart_info['plot_fill'] or chart_info['plot_line']:
        sp = ['<c:spPr>']
        if chart_info['plot_fill']:
            sp.append(f'<a:solidFill><a:srgbClr val="{chart_info["plot_fill"]}"/></a:solidFill>')
        if chart_info['plot_line']:
            sp.append(f'<a:ln w="9525"><a:solidFill><a:srgbClr val="{chart_info["plot_line"]}"/></a:solidFill></a:ln>')
        sp.append('</c:spPr>')
        parts.append(''.join(sp))
    parts.append('</c:plotArea>')
    if chart_info['has_legend']:
        parts.append('<c:legend><c:legendPos val="r"/><c:overlay val="0"/></c:legend>')
    parts.append('<c:plotVisOnly val="1"/></c:chart></c:chartSpace>')
    return ''.join(parts).encode('utf-8')


def _extract_biff8_drawings_and_charts(raw, book):
    stream = _biff_stream_bytes(raw)
    if not stream:
        return {}, {}, []
    records = list(_iter_biff_records(stream))
    if not records:
        return {}, {}, []

    # Merge CONTINUE records for MSODRAWINGGROUP (0x00EB) and MSODRAWING (0x00EC).
    merged = []
    idx = 0
    while idx < len(records):
        off, rec_id, payload = records[idx]
        if rec_id in (0x00EB, 0x00EC):
            chunks = [payload]
            while idx + 1 < len(records) and records[idx + 1][1] == 0x003C:
                idx += 1
                chunks.append(records[idx][2])
            merged.append((off, rec_id, b''.join(chunks)))
        else:
            merged.append((off, rec_id, payload))
        idx += 1

    boundsheets = []
    supbooks = []
    extern_raw = None
    bstore_images = []
    global_end = len(merged)

    for i, (off, rec_id, payload) in enumerate(merged):
        if i > 0 and rec_id == 0x0809:
            global_end = i
            break
        if rec_id == 0x0085 and len(payload) >= 8:  # BOUNDSHEET
            bof_offset, grbit = struct.unpack_from('<IH', payload, 0)
            name, _ = _read_biff_unicode(payload, 6, two_byte_len=False)
            boundsheets.append({
                'bof_offset': bof_offset,
                'visibility': grbit & 0x03,
                'dt': (grbit >> 8) & 0xFF,
                'name': name,
            })
        elif rec_id == 0x01AE and len(payload) >= 4:  # SUPBOOK
            _, tag = struct.unpack_from('<HH', payload, 0)
            supbooks.append(tag == 0x0401)
        elif rec_id == 0x0017:  # EXTERNSHEET
            extern_raw = payload
        elif rec_id == 0x00EB:  # MSODRAWINGGROUP
            bstore_images.extend(_parse_bstore_images(payload))

    sheet_names_list = [bs['name'] for bs in boundsheets]
    extern_sheets = {}
    if extern_raw and len(extern_raw) >= 2:
        cxti = struct.unpack_from('<H', extern_raw, 0)[0]
        for ixti in range(cxti):
            pos = 2 + ixti * 6
            if pos + 6 > len(extern_raw):
                break
            i_sup, itab_first, _ = struct.unpack_from('<HHH', extern_raw, pos)
            if 0 <= i_sup < len(supbooks) and supbooks[i_sup] and 0 <= itab_first < len(sheet_names_list):
                extern_sheets[ixti] = sheet_names_list[itab_first]

    offset_to_index = {off: idx for idx, (off, _, _) in enumerate(merged)}
    images_by_sheet = {}
    charts_by_sheet = {}
    chart_sheets = []

    for bs in boundsheets:
        start_idx = offset_to_index.get(bs['bof_offset'])
        if start_idx is None:
            continue
        if bs['dt'] == 0x02:  # Dedicated Chart sheet
            chart_info, _ = _parse_chart_substream(merged, start_idx, bs['name'], extern_sheets)
            chart_sheets.append({
                'name': bs['name'],
                'visibility': bs['visibility'],
                'chart_xml': _build_chart_xml(chart_info, book),
            })
            continue
        if bs['dt'] != 0x00:
            continue

        # Worksheet substream
        sname = bs['name']
        s_images = []
        s_charts = []
        last_anchor = None
        last_pib = None
        pending_chart_anchor = None
        i = start_idx + 1
        depth = 0
        while i < len(merged):
            _, rec_id, payload = merged[i]
            if rec_id == 0x0809:
                dt = struct.unpack_from('<HH', payload, 0)[1] if len(payload) >= 4 else 0
                if dt == 0x0020:
                    chart_info, i = _parse_chart_substream(merged, i, sname, extern_sheets)
                    anchor = pending_chart_anchor or last_anchor or {
                        'col1': 1, 'dx1': 0, 'row1': 1, 'dy1': 0,
                        'col2': 9, 'dx2': 0, 'row2': 16, 'dy2': 0,
                    }
                    pending_chart_anchor = None
                    s_charts.append({'anchor': anchor, 'chart_xml': _build_chart_xml(chart_info, book)})
                    continue
                depth += 1
                i += 1
                continue
            if rec_id == 0x000A:  # EOF
                if depth == 0:
                    break
                depth -= 1
                i += 1
                continue
            if depth == 0:
                if rec_id == 0x00EC:  # MSODRAWING
                    anchor, pib = _parse_msodrawing_chunk(payload)
                    if anchor:
                        last_anchor = anchor
                    if pib is not None:
                        last_pib = pib
                elif rec_id == 0x005D:  # OBJ
                    ot = _parse_obj_type(payload)
                    if ot == 0x0005:
                        pending_chart_anchor = last_anchor
                        last_pib = None
                    elif last_pib is not None and 1 <= last_pib <= len(bstore_images):
                        img_data = bstore_images[last_pib - 1]
                        if img_data and last_anchor:
                            s_images.append({'anchor': last_anchor, 'bytes': img_data})
                        last_pib = None
                    else:
                        last_pib = None
            i += 1
        if s_images:
            images_by_sheet[sname] = s_images
        if s_charts:
            charts_by_sheet[sname] = s_charts

    return images_by_sheet, charts_by_sheet, chart_sheets


def _anchor_markers(anchor, ws):
    def col_emu(col_idx, dx):
        col_letter = get_column_letter(col_idx + 1)
        dim = ws.column_dimensions.get(col_letter)
        width = dim.width if dim and dim.width is not None else 8.43
        px = width * 7.0 + 5.0
        return int(round(px * (dx / 1024.0) * 9525.0))

    def row_emu(row_idx, dy):
        dim = ws.row_dimensions.get(row_idx + 1)
        pts = dim.height if dim and dim.height is not None else 15.0
        px = pts * 96.0 / 72.0
        return int(round(px * (dy / 256.0) * 9525.0))

    start = AnchorMarker(
        col=max(0, anchor['col1']), colOff=col_emu(anchor['col1'], anchor['dx1']),
        row=max(0, anchor['row1']), rowOff=row_emu(anchor['row1'], anchor['dy1']),
    )
    end = AnchorMarker(
        col=max(0, anchor['col2']), colOff=col_emu(anchor['col2'], anchor['dx2']),
        row=max(0, anchor['row2']), rowOff=row_emu(anchor['row2'], anchor['dy2']),
    )
    return start, end


def _inject_charts_into_xlsx(xlsx_bytes, chart_assignments):
    """Inject generated chart XML parts into an openpyxl-saved .xlsx ZIP.

    chart_assignments maps sheet_name -> [{'anchor': dict, 'chart_xml': bytes}].
    """
    if not chart_assignments:
        return xlsx_bytes

    parts = {}
    with ZipFile(BytesIO(xlsx_bytes)) as archive:
        names = archive.namelist()
        for name in names:
            parts[name] = archive.read(name)

    book_xml = ET.fromstring(parts['xl/workbook.xml'])
    book_rels = ET.fromstring(parts['xl/_rels/workbook.xml.rels'])
    rel_map = {el.get('Id'): el.get('Target') for el in book_rels}
    sheet_paths = {}
    for item in book_xml.find(f'{{{NS_S}}}sheets'):
        rid = item.get(f'{{{NS_R}}}id')
        target = rel_map[rid]
        sheet_paths[item.get('name')] = target.lstrip('/') if target.startswith('/') else posixpath.normpath(posixpath.join('xl', target))

    ct_root = ET.fromstring(parts['[Content_Types].xml'])
    existing_overrides = {el.get('PartName') for el in ct_root}

    def add_override(part_path, content_type):
        pname = '/' + part_path.lstrip('/')
        if pname not in existing_overrides:
            ET.SubElement(ct_root, f'{{{NS_CT}}}Override', {'PartName': pname, 'ContentType': content_type})
            existing_overrides.add(pname)

    chart_counter = 1
    while f'xl/charts/chart{chart_counter}.xml' in parts:
        chart_counter += 1
    drawing_counter = 1
    while f'xl/drawings/drawing{drawing_counter}.xml' in parts:
        drawing_counter += 1

    for sheet_name, items in chart_assignments.items():
        sheet_part = sheet_paths.get(sheet_name)
        if not sheet_part or sheet_part not in parts:
            continue
        sheet_root = ET.fromstring(parts[sheet_part])
        sheet_rels_path = posixpath.join(posixpath.dirname(sheet_part), '_rels', posixpath.basename(sheet_part) + '.rels')
        if sheet_rels_path in parts:
            sheet_rels = ET.fromstring(parts[sheet_rels_path])
        else:
            sheet_rels = ET.Element(f'{{{NS_REL}}}Relationships')

        drawing_el = sheet_root.find(f'{{{NS_S}}}drawing')
        drawing_part = None
        if drawing_el is not None:
            dr_id = drawing_el.get(f'{{{NS_R}}}id')
            for rel in sheet_rels:
                if rel.get('Id') == dr_id:
                    target = rel.get('Target', '')
                    drawing_part = target.lstrip('/') if target.startswith('/') else posixpath.normpath(posixpath.join(posixpath.dirname(sheet_part), target))
                    break

        if not drawing_part or drawing_part not in parts:
            drawing_part = f'xl/drawings/drawing{drawing_counter}.xml'
            drawing_counter += 1
            used_ids = {el.get('Id') for el in sheet_rels}
            rid_num = 1
            while f'rId{rid_num}' in used_ids:
                rid_num += 1
            rid = f'rId{rid_num}'
            ET.SubElement(sheet_rels, f'{{{NS_REL}}}Relationship', {
                'Id': rid,
                'Type': f'{NS_R}/drawing',
                'Target': posixpath.relpath(drawing_part, posixpath.dirname(sheet_part)),
            })
            dr_node = ET.SubElement(sheet_root, f'{{{NS_S}}}drawing', {f'{{{NS_R}}}id': rid})
            # Ensure <drawing> sits after sheetData/mergeCells/etc. (already appended at end before extLst if any)
            ext_lst = sheet_root.find(f'{{{NS_S}}}extLst')
            if ext_lst is not None:
                sheet_root.remove(dr_node)
                sheet_root.insert(list(sheet_root).index(ext_lst), dr_node)
            parts[drawing_part] = f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?><xdr:wsDr xmlns:xdr="{NS_XDR}" xmlns:a="{NS_A}" xmlns:r="{NS_R}"/>'.encode('utf-8')
            add_override(drawing_part, 'application/vnd.openxmlformats-officedocument.drawing+xml')
            parts[sheet_part] = ET.tostring(sheet_root, encoding='utf-8', xml_declaration=True)
            parts[sheet_rels_path] = ET.tostring(sheet_rels, encoding='utf-8', xml_declaration=True)

        dr_rels_path = posixpath.join(posixpath.dirname(drawing_part), '_rels', posixpath.basename(drawing_part) + '.rels')
        dr_rels = ET.fromstring(parts[dr_rels_path]) if dr_rels_path in parts else ET.Element(f'{{{NS_REL}}}Relationships')
        dr_root = ET.fromstring(parts[drawing_part])

        used_dr_ids = {el.get('Id') for el in dr_rels}
        dr_rid_num = 1
        nv_id = len(dr_root) + 1

        for item in items:
            chart_part = f'xl/charts/chart{chart_counter}.xml'
            chart_counter += 1
            parts[chart_part] = item['chart_xml']
            add_override(chart_part, 'application/vnd.openxmlformats-officedocument.drawingml.chart+xml')

            while f'rId{dr_rid_num}' in used_dr_ids:
                dr_rid_num += 1
            c_rid = f'rId{dr_rid_num}'
            used_dr_ids.add(c_rid)
            ET.SubElement(dr_rels, f'{{{NS_REL}}}Relationship', {
                'Id': c_rid,
                'Type': f'{NS_R}/chart',
                'Target': posixpath.relpath(chart_part, posixpath.dirname(drawing_part)),
            })

            anchor = item['anchor']
            tc = ET.SubElement(dr_root, f'{{{NS_XDR}}}twoCellAnchor')
            fr = ET.SubElement(tc, f'{{{NS_XDR}}}from')
            ET.SubElement(fr, f'{{{NS_XDR}}}col').text = str(max(0, anchor['col1']))
            ET.SubElement(fr, f'{{{NS_XDR}}}colOff').text = str(int(anchor['dx1'] * 800))
            ET.SubElement(fr, f'{{{NS_XDR}}}row').text = str(max(0, anchor['row1']))
            ET.SubElement(fr, f'{{{NS_XDR}}}rowOff').text = str(int(anchor['dy1'] * 700))
            to = ET.SubElement(tc, f'{{{NS_XDR}}}to')
            ET.SubElement(to, f'{{{NS_XDR}}}col').text = str(max(anchor['col1'] + 1, anchor['col2']))
            ET.SubElement(to, f'{{{NS_XDR}}}colOff').text = str(int(anchor['dx2'] * 800))
            ET.SubElement(to, f'{{{NS_XDR}}}row').text = str(max(anchor['row1'] + 1, anchor['row2']))
            ET.SubElement(to, f'{{{NS_XDR}}}rowOff').text = str(int(anchor['dy2'] * 700))

            gf = ET.SubElement(tc, f'{{{NS_XDR}}}graphicFrame', {'macro': ''})
            nv = ET.SubElement(gf, f'{{{NS_XDR}}}nvGraphicFramePr')
            ET.SubElement(nv, f'{{{NS_XDR}}}cNvPr', {'id': str(nv_id), 'name': f'Gráfico {nv_id}'})
            nv_id += 1
            ET.SubElement(nv, f'{{{NS_XDR}}}cNvGraphicFramePr')
            xfrm = ET.SubElement(gf, f'{{{NS_XDR}}}xfrm')
            ET.SubElement(xfrm, f'{{{NS_A}}}off', {'x': '0', 'y': '0'})
            ET.SubElement(xfrm, f'{{{NS_A}}}ext', {'cx': '0', 'cy': '0'})
            gr = ET.SubElement(gf, f'{{{NS_A}}}graphic')
            gd = ET.SubElement(gr, f'{{{NS_A}}}graphicData', {'uri': NS_C})
            ET.SubElement(gd, f'{{{NS_C}}}chart', {f'{{{NS_R}}}id': c_rid})
            ET.SubElement(tc, f'{{{NS_XDR}}}clientData')

        parts[drawing_part] = ET.tostring(dr_root, encoding='utf-8', xml_declaration=True)
        parts[dr_rels_path] = ET.tostring(dr_rels, encoding='utf-8', xml_declaration=True)

    parts['[Content_Types].xml'] = ET.tostring(ct_root, encoding='utf-8', xml_declaration=True)
    output = BytesIO()
    with ZipFile(output, 'w', compression=ZIP_DEFLATED) as out_zip:
        for name, data in parts.items():
            out_zip.writestr(name, data)
    return output.getvalue()


# ---------------------------------------------------------------------------
# Excel 2003 XML (SpreadsheetML) Converter
# ---------------------------------------------------------------------------

def _safe_float(raw, default):
    if raw is None or raw == '':
        return default
    try:
        value = float(raw)
        return value if math.isfinite(value) else default
    except (ValueError, TypeError):
        return default


def _safe_int(raw, default, *, minimum=None):
    if raw is None or raw == '':
        return default
    try:
        value = int(float(raw))
    except (ValueError, TypeError):
        return default
    if minimum is not None and value < minimum:
        return minimum
    return value


def _valid_hex_color(raw, default=None):
    cleaned = (str(raw or '')).strip().lstrip('#')
    return cleaned if re.fullmatch(r'[0-9a-fA-F]{6}', cleaned) else default


def _xml_xls_to_xlsx(raw):
    encoding = 'utf-16' if raw[:2] in (b'\xff\xfe', b'\xfe\xff') else 'utf-8'
    try:
        root = SafeET.fromstring(raw.decode(encoding, errors='replace'))
    except Exception as exc:
        raise ValidationError(INVALID_XLS_ERROR) from exc

    ss_ns = 'urn:schemas-microsoft-com:office:spreadsheet'
    styles_map = {}

    def ss_attr(el, name, default=None):
        return el.get(f'{{{ss_ns}}}{name}', el.get(name, default))

    border_line_map = {
        'Continuous': 'thin',
        'Dash': 'dashed',
        'Dot': 'dotted',
        'DashDot': 'dashDot',
        'DashDotDot': 'dashDotDot',
        'SlantDashDot': 'slantDashDot',
        'Double': 'double',
    }

    for style_el in root.findall(f'.//{{{ss_ns}}}Style'):
        sid = ss_attr(style_el, 'ID')
        if not sid:
            continue
        font_el = style_el.find(f'{{{ss_ns}}}Font')
        font_size = _safe_float(ss_attr(font_el, 'Size', 10), 10) if font_el is not None else 10
        if font_size <= 0:
            font_size = 10
        font = Font(
            name=ss_attr(font_el, 'FontName', 'Arial') if font_el is not None else 'Arial',
            size=font_size,
            bold=ss_attr(font_el, 'Bold') == '1' if font_el is not None else False,
            italic=ss_attr(font_el, 'Italic') == '1' if font_el is not None else False,
            underline='single' if font_el is not None and ss_attr(font_el, 'Underline') else None,
            strike=ss_attr(font_el, 'StrikeThrough') == '1' if font_el is not None else False,
            color=_valid_hex_color(ss_attr(font_el, 'Color', '')) if font_el is not None else None,
        )
        fill = PatternFill()
        int_el = style_el.find(f'{{{ss_ns}}}Interior')
        if int_el is not None and ss_attr(int_el, 'Pattern') == 'Solid':
            col = _valid_hex_color(ss_attr(int_el, 'Color'))
            if col:
                fill = PatternFill(fill_type='solid', fgColor=col)

        sides = {}
        borders_el = style_el.find(f'{{{ss_ns}}}Borders')
        if borders_el is not None:
            for b_el in borders_el.findall(f'{{{ss_ns}}}Border'):
                pos = (ss_attr(b_el, 'Position') or '').lower()
                if pos not in ('top', 'right', 'bottom', 'left'):
                    continue
                line = ss_attr(b_el, 'LineStyle', 'Continuous')
                weight = _safe_int(ss_attr(b_el, 'Weight', 1), 1, minimum=0)
                bstyle = border_line_map.get(line, 'thin')
                if line == 'Continuous':
                    bstyle = 'thick' if weight >= 3 else 'medium' if weight == 2 else 'thin'
                bcol = _valid_hex_color(ss_attr(b_el, 'Color'), '000000')
                sides[pos] = Side(style=bstyle, color=bcol)
        border = Border(**sides)

        al_el = style_el.find(f'{{{ss_ns}}}Alignment')
        horiz = (ss_attr(al_el, 'Horizontal') or 'general').lower() if al_el is not None else 'general'
        vert = (ss_attr(al_el, 'Vertical') or 'bottom').lower() if al_el is not None else 'bottom'
        alignment = Alignment(
            horizontal=horiz if horiz in ('left', 'center', 'right', 'justify', 'distributed') else 'general',
            vertical=vert if vert in ('top', 'center', 'bottom', 'justify', 'distributed') else 'bottom',
            wrap_text=ss_attr(al_el, 'WrapText') == '1' if al_el is not None else False,
            shrink_to_fit=ss_attr(al_el, 'ShrinkToFit') == '1' if al_el is not None else False,
        )
        nf_el = style_el.find(f'{{{ss_ns}}}NumberFormat')
        nf = ss_attr(nf_el, 'Format', 'General') if nf_el is not None else 'General'
        styles_map[sid] = (font, fill, border, alignment, nf, bool(sides), fill.fill_type is not None)

    wb = Workbook()
    wb.remove(wb.active)
    worksheets = root.findall(f'{{{ss_ns}}}Worksheet')
    if not worksheets:
        raise ValidationError(INVALID_XLS_ERROR)

    used_sheet_names = set()

    def _safe_sheet_title(raw_name, fallback):
        base = re.sub(r'[\\/*?:\[\]]', '-', str(raw_name or fallback)).strip().strip("'")[:31] or fallback
        candidate = base
        idx = 2
        while candidate.casefold() in used_sheet_names:
            suffix = f' ({idx})'
            candidate = base[:31 - len(suffix)] + suffix
            idx += 1
        used_sheet_names.add(candidate.casefold())
        return candidate

    for ws_idx, ws_el in enumerate(worksheets):
        name = _safe_sheet_title(ss_attr(ws_el, 'Name'), f'Hoja{ws_idx + 1}')
        ws = wb.create_sheet(title=name)
        table = ws_el.find(f'{{{ss_ns}}}Table')
        if table is None:
            continue
        col_cursor = 1
        for col_el in table.findall(f'{{{ss_ns}}}Column'):
            idx_attr = ss_attr(col_el, 'Index')
            if idx_attr:
                col_cursor = _safe_int(idx_attr, col_cursor, minimum=1)
            span = _safe_int(ss_attr(col_el, 'Span', 0), 0, minimum=0)
            width = _safe_float(ss_attr(col_el, 'Width'), 0.0)
            hidden = ss_attr(col_el, 'Hidden') == '1'
            for offset in range(span + 1):
                c_idx = col_cursor + offset
                if c_idx > MAX_XLS_COLUMNS:
                    break
                dim = ws.column_dimensions[get_column_letter(c_idx)]
                if width > 0:
                    dim.width = width / 5.25
                if hidden:
                    dim.hidden = True
            col_cursor += span + 1

        pending_merges = []
        row_cursor = 1
        for row_el in table.findall(f'{{{ss_ns}}}Row'):
            idx_attr = ss_attr(row_el, 'Index')
            if idx_attr:
                row_cursor = _safe_int(idx_attr, row_cursor, minimum=1)
            if row_cursor > MAX_XLS_ROWS:
                break
            height = _safe_float(ss_attr(row_el, 'Height'), 0.0)
            if height > 0:
                ws.row_dimensions[row_cursor].height = height
            if ss_attr(row_el, 'Hidden') == '1':
                ws.row_dimensions[row_cursor].hidden = True
            row_sid = ss_attr(row_el, 'StyleID')

            col_cursor = 1
            for cell_el in row_el.findall(f'{{{ss_ns}}}Cell'):
                c_idx_attr = ss_attr(cell_el, 'Index')
                if c_idx_attr:
                    col_cursor = _safe_int(c_idx_attr, col_cursor, minimum=1)
                if col_cursor > MAX_XLS_COLUMNS:
                    break
                data_el = cell_el.find(f'{{{ss_ns}}}Data')
                val = None
                is_text = False
                if data_el is not None:
                    dtype = ss_attr(data_el, 'Type', 'String')
                    text = ''.join(data_el.itertext())
                    if dtype == 'Number':
                        try:
                            num = float(text)
                            val = int(num) if num.is_integer() else num
                        except ValueError:
                            val = ILLEGAL_CHARACTERS_RE.sub('', text)
                            is_text = True
                    elif dtype == 'Boolean':
                        val = text.strip() in ('1', 'true', 'TRUE')
                    elif dtype == 'DateTime':
                        try:
                            val = datetime.fromisoformat(text.replace('Z', ''))
                        except ValueError:
                            val = ILLEGAL_CHARACTERS_RE.sub('', text)
                            is_text = True
                    else:
                        val = ILLEGAL_CHARACTERS_RE.sub('', text)
                        is_text = True

                cell = ws.cell(row=row_cursor, column=col_cursor, value=val)
                if is_text and val is not None:
                    cell.data_type = 's'
                sid = ss_attr(cell_el, 'StyleID') or row_sid
                if sid and sid in styles_map:
                    _apply_cached_style(cell, styles_map[sid])

                m_across = _safe_int(ss_attr(cell_el, 'MergeAcross', 0), 0, minimum=0)
                m_down = _safe_int(ss_attr(cell_el, 'MergeDown', 0), 0, minimum=0)
                if (m_across or m_down) and row_cursor + m_down <= MAX_XLS_ROWS and col_cursor + m_across <= MAX_XLS_COLUMNS:
                    pending_merges.append((row_cursor, row_cursor + m_down, col_cursor, col_cursor + m_across))
                col_cursor += 1 + m_across
            row_cursor += 1

        for r1, r2, c1, c2 in pending_merges:
            ws.merge_cells(start_row=r1, end_row=r2, start_column=c1, end_column=c2)

    output = BytesIO()
    wb.save(output)
    wb.close()
    return output.getvalue()


def xls_to_xlsx(upload_or_bytes):
    """Convert an uploaded .xls file or raw bytes into static .xlsx bytes."""
    if isinstance(upload_or_bytes, (bytes, bytearray, memoryview)):
        raw = bytes(upload_or_bytes)
    else:
        max_bytes = getattr(settings, 'PLAN_UPLOAD_MAX_BYTES', 20 * 1024 * 1024)
        if not upload_or_bytes.size or upload_or_bytes.size > max_bytes:
            raise ValidationError('El Excel debe tener contenido y pesar como máximo 20 MB.')
        raw = upload_or_bytes.read()

    if not raw or len(raw) > getattr(settings, 'PLAN_UPLOAD_MAX_BYTES', 20 * 1024 * 1024):
        raise ValidationError('El Excel debe tener contenido y pesar como máximo 20 MB.')

    if _is_spreadsheetml(raw):
        return _xml_xls_to_xlsx(raw)

    if not _is_biff_or_ole(raw):
        raise ValidationError(INVALID_XLS_ERROR)

    try:
        book = xlrd.open_workbook(file_contents=raw, formatting_info=True)
    except NotImplementedError:
        try:
            book = xlrd.open_workbook(file_contents=raw, formatting_info=False)
        except Exception as exc:
            raise ValidationError(INVALID_XLS_ERROR) from exc
    except Exception as exc:
        raise ValidationError(INVALID_XLS_ERROR) from exc

    try:
        if not book.nsheets:
            raise ValidationError(INVALID_XLS_ERROR)

        xf_cache = _xf_styles(book) if book.formatting_info else {}
        images_by_sheet, charts_by_sheet, chart_sheets = _extract_biff8_drawings_and_charts(raw, book)

        out_wb = Workbook()
        out_wb.remove(out_wb.active)
        chart_assignments = {}
        used_biff_titles = set()

        def _unique_biff_title(raw_name, fallback):
            base = re.sub(r'[\\/*?:\[\]]', '-', str(raw_name or fallback)).strip().strip("'")[:31] or fallback
            candidate = base
            idx = 2
            while candidate.casefold() in used_biff_titles:
                suffix = f' ({idx})'
                candidate = base[:31 - len(suffix)] + suffix
                idx += 1
            used_biff_titles.add(candidate.casefold())
            return candidate

        for s_idx in range(book.nsheets):
            src = book.sheet_by_index(s_idx)
            title = _unique_biff_title(src.name, f'Hoja{s_idx + 1}')
            ws = out_wb.create_sheet(title=title)
            if src.visibility == 1:
                ws.sheet_state = 'hidden'
            elif src.visibility == 2:
                ws.sheet_state = 'veryHidden'

            if book.formatting_info:
                ws.views.sheetView[0].showGridLines = bool(src.show_grid_lines)

                for col_idx, col_info in src.colinfo_map.items():
                    if col_idx >= MAX_XLS_COLUMNS:
                        continue
                    dim = ws.column_dimensions[get_column_letter(col_idx + 1)]
                    if col_info.width:
                        dim.width = col_info.width / 256.0
                    if col_info.hidden:
                        dim.hidden = True

                for row_idx, row_info in src.rowinfo_map.items():
                    if row_idx >= MAX_XLS_ROWS:
                        continue
                    dim = ws.row_dimensions[row_idx + 1]
                    if row_info.height:
                        dim.height = row_info.height / 20.0
                    if row_info.hidden:
                        dim.hidden = True

            max_r = min(src.nrows, MAX_XLS_ROWS)
            max_c = min(src.ncols, MAX_XLS_COLUMNS)
            merged_ranges = list(getattr(src, 'merged_cells', ()))
            for rlo, rhi, clo, chi in merged_ranges:
                max_r = max(max_r, min(rhi, MAX_XLS_ROWS))
                max_c = max(max_c, min(chi, MAX_XLS_COLUMNS))

            styled_cells = 0
            for r in range(max_r):
                row_info = src.rowinfo_map.get(r) if book.formatting_info else None
                row_xf = row_info.xf_index if row_info and getattr(row_info, 'has_default_xf_index', False) else None
                for c in range(max_c):
                    has_cell = r < src.nrows and c < src.ncols
                    ctype = src.cell_type(r, c) if has_cell else xlrd.XL_CELL_EMPTY
                    cval = src.cell_value(r, c) if has_cell else None
                    val, is_text = _xlrd_cell_value(ctype, cval, book.datemode)

                    xf_idx = None
                    if book.formatting_info and has_cell:
                        xf_idx = src.cell_xf_index(r, c)
                    if xf_idx is None and book.formatting_info:
                        if row_xf is not None:
                            xf_idx = row_xf
                        elif c in src.colinfo_map:
                            xf_idx = src.colinfo_map[c].xf_index

                    style_entry = xf_cache.get(xf_idx) if xf_idx is not None else None
                    needs_cell = val is not None or (
                        style_entry is not None and (style_entry[5] or style_entry[6])
                    )
                    if not needs_cell:
                        continue
                    if val is None and styled_cells >= MAX_XLS_STYLED_CELLS:
                        continue
                    cell = ws.cell(row=r + 1, column=c + 1, value=val)
                    if is_text and val is not None:
                        cell.data_type = 's'
                    if style_entry is not None:
                        _apply_cached_style(cell, style_entry)
                        styled_cells += 1

            for rlo, rhi, clo, chi in merged_ranges:
                if rlo < rhi and clo < chi and rhi <= MAX_XLS_ROWS and chi <= MAX_XLS_COLUMNS:
                    ws.merge_cells(start_row=rlo + 1, end_row=rhi, start_column=clo + 1, end_column=chi)

            for img_item in images_by_sheet.get(src.name, ()):
                try:
                    img = OpenpyxlImage(BytesIO(img_item['bytes']))
                    start, end = _anchor_markers(img_item['anchor'], ws)
                    img.anchor = TwoCellAnchor(_from=start, to=end)
                    ws.add_image(img)
                except Exception:
                    continue

            if src.name in charts_by_sheet:
                chart_assignments[ws.title] = charts_by_sheet[src.name]

        for cs in chart_sheets:
            candidate = _unique_biff_title(cs['name'], 'Gráfico')
            ws = out_wb.create_sheet(title=candidate)
            if cs['visibility'] == 1:
                ws.sheet_state = 'hidden'
            elif cs['visibility'] == 2:
                ws.sheet_state = 'veryHidden'
            ws['A1'] = ''
            chart_assignments[candidate] = [{
                'anchor': {'col1': 0, 'dx1': 0, 'row1': 0, 'dy1': 0, 'col2': 13, 'dx2': 0, 'row2': 27, 'dy2': 0},
                'chart_xml': cs['chart_xml'],
            }]

        if not out_wb.sheetnames:
            raise ValidationError(INVALID_XLS_ERROR)

        output = BytesIO()
        out_wb.save(output)
        out_wb.close()
        result = output.getvalue()
        if chart_assignments:
            result = _inject_charts_into_xlsx(result, chart_assignments)
        return result
    finally:
        book.release_resources()
