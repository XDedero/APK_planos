"""Render worksheet line charts from their original DrawingML, without saving it.

Reading the original XML matters: openpyxl's chart reader discards plot-area
fills and some manual layout information in older equipment workbooks.
"""

import base64
from io import BytesIO
import math
import posixpath
import re
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from openpyxl.utils.cell import range_to_tuple

NS = {
    's': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main',
    'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships',
    'c': 'http://schemas.openxmlformats.org/drawingml/2006/chart',
    'a': 'http://schemas.openxmlformats.org/drawingml/2006/main',
    'xdr': 'http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing',
}
SVG = 'http://www.w3.org/2000/svg'
PALETTE = ['#000080', '#FF00FF', '#FFFF00', '#00FFFF', '#800080', '#800000']


def _resolve_member(archive, by_lower, part, target):
    normalized = (target or '').replace('\\', '/')
    if not normalized:
        return None
    resolved = normalized.lstrip('/') if normalized.startswith('/') else posixpath.normpath(posixpath.join(posixpath.dirname(part), normalized))
    return by_lower.get(resolved.lower())


def relationships(archive, part, by_lower=None):
    by_lower = by_lower or {name.lower(): name for name in archive.namelist()}
    path = posixpath.join(posixpath.dirname(part), '_rels', posixpath.basename(part) + '.rels')
    member = by_lower.get(path.lower())
    if not member:
        return {}
    result = {}
    try:
        relations = ET.fromstring(archive.read(member))
    except ET.ParseError:
        return {}
    for relation in relations:
        if relation.get('TargetMode') == 'External':
            continue
        target_member = _resolve_member(archive, by_lower, part, relation.get('Target', ''))
        if target_member and relation.get('Id'):
            result[relation.get('Id')] = target_member
    return result


def _float_attr(raw, default=0.0):
    if raw is None:
        return default
    text = str(raw).strip()
    if text.endswith('%'):
        text = text[:-1].strip()
    try:
        value = float(text)
        return value if math.isfinite(value) else default
    except (ValueError, TypeError):
        return default


def number(element, path, default=0, attribute='val'):
    node = element.find(path, NS) if element is not None else None
    try:
        value = float(node.get(attribute) if attribute else node.text)
        return value if math.isfinite(value) else default
    except (ValueError, TypeError, AttributeError):
        return default


def color(element, default='#000000'):
    if element is None:
        return default
    for tag in ('srgbClr', 'sysClr'):
        node = element.find('.//a:' + tag, NS)
        if node is not None:
            value = node.get('lastClr') or node.get('val', '')
            if re.fullmatch(r'[0-9a-fA-F]{6}', value):
                return '#' + value
    return default


def axis_offset(layout, axis, index):
    default = layout['default_column_width' if axis == 'col' else 'default_row_height']
    sizes = layout['column_widths' if axis == 'col' else 'row_heights']
    hidden = set(layout['hidden_columns' if axis == 'col' else 'hidden_rows'])
    # Drawing markers are zero based. Sparse dimensions also work for distant
    # anchors without iterating a million rows.
    total = default * index
    for key, size in sizes.items():
        try:
            col_or_row = int(key)
        except (TypeError, ValueError):
            continue
        if 1 <= col_or_row <= index:
            total += (0 if col_or_row in hidden else size) - default
    for key in hidden:
        if 1 <= key <= index and str(key) not in sizes:
            total -= default
    return total


def anchor_rect(anchor, layout):
    start = anchor.find('xdr:from', NS)
    if start is None:
        position = anchor.find('xdr:pos', NS)
        if position is None:
            return None
        x, y = _float_attr(position.get('x'), 0) / 9525, _float_attr(position.get('y'), 0) / 9525
    else:
        x = axis_offset(layout, 'col', int(number(start, 'xdr:col', attribute=None))) + number(start, 'xdr:colOff', attribute=None) / 9525
        y = axis_offset(layout, 'row', int(number(start, 'xdr:row', attribute=None))) + number(start, 'xdr:rowOff', attribute=None) / 9525
    end = anchor.find('xdr:to', NS)
    extent = anchor.find('xdr:ext', NS)
    if end is not None:
        width = axis_offset(layout, 'col', int(number(end, 'xdr:col', attribute=None))) + number(end, 'xdr:colOff', attribute=None) / 9525 - x
        height = axis_offset(layout, 'row', int(number(end, 'xdr:row', attribute=None))) + number(end, 'xdr:rowOff', attribute=None) / 9525 - y
    elif extent is not None:
        width, height = _float_attr(extent.get('cx'), 0) / 9525, _float_attr(extent.get('cy'), 0) / 9525
    else:
        return None
    if not all(math.isfinite(v) and 0 <= v <= 1e9 for v in (x, y, width, height)) or width == 0 or height == 0:
        return None
    return {'x': x, 'y': y, 'width': width, 'height': height}


def reference_values(source, workbook, *, numeric=False):
    if source is None:
        return []
    cache = source.find('.//c:numCache', NS)
    if cache is None:
        cache = source.find('.//c:strCache', NS)
    if cache is None:
        cache = source.find('c:numLit', NS)
    count = min(10000, max(0, int(number(cache, 'c:ptCount'))))
    values = [None] * count
    if cache is not None:
        for point in cache.findall('c:pt', NS):
            try:
                index = int(point.get('idx', '-1'))
            except (TypeError, ValueError):
                continue
            if 0 <= index < count:
                values[index] = point.findtext('c:v', default='', namespaces=NS)
    formula = source.findtext('.//c:f', default='', namespaces=NS)
    if formula:
        try:
            sheet_name, (left, top, right, bottom) = range_to_tuple(formula)
            if sheet_name in workbook.sheetnames and (right - left + 1) * (bottom - top + 1) <= 10000:
                source_values = [cell.value for row in workbook[sheet_name].iter_rows(min_row=top, max_row=bottom, min_col=left, max_col=right) for cell in row]
                if len(source_values) > len(values):
                    values.extend([None] * (len(source_values) - len(values)))
                for index, value in enumerate(source_values):
                    if value is not None and not (isinstance(value, str) and value.startswith('=')):
                        values[index] = value
        except (ValueError, TypeError, KeyError):
            pass
    if numeric:
        for index, value in enumerate(values):
            try:
                converted = float(value) if value is not None and value != '' and not isinstance(value, bool) else None
                values[index] = converted if converted is not None and math.isfinite(converted) else None
            except (TypeError, ValueError):
                values[index] = None
    return values


def svg_node(parent, tag, text=None, **attributes):
    node = ET.SubElement(parent, '{' + SVG + '}' + tag, {key.replace('_', '-'): f'{value:g}' if isinstance(value, float) else str(value) for key, value in attributes.items()})
    if text is not None:
        node.text = str(text)
    return node


def paint(root, shape, identifier, default='#FFFFFF'):
    if shape is None:
        return default
    if shape.find('a:noFill', NS) is not None:
        return 'none'
    gradient = shape.find('a:gradFill', NS)
    if gradient is None:
        return color(shape.find('a:solidFill', NS), default)
    defs = svg_node(root, 'defs')
    fill = svg_node(defs, 'linearGradient', id=identifier, x1='0%', y1='0%', x2='0%', y2='100%')
    for stop in gradient.findall('a:gsLst/a:gs', NS):
        svg_node(fill, 'stop', offset=f'{_float_attr(stop.get("pos"), 0) / 1000:g}%', stop_color=color(stop, default))
    return f'url(#{identifier})'


def line_style(shape, default='#000000', width=.5):
    line = shape.find('a:ln', NS) if shape is not None else None
    if line is None:
        return {'stroke': default, 'stroke_width': width}
    return {'stroke': 'none' if line.find('a:noFill', NS) is not None else color(line, default), 'stroke_width': _float_attr(line.get('w'), width * 9525) / 9525}


def manual_rect(element, width, height, fallback):
    manual = element.find('c:layout/c:manualLayout', NS) if element is not None else None
    if manual is None or width <= 0 or height <= 0:
        return fallback
    rect = tuple(number(manual, 'c:' + key, default) * extent for key, default, extent in zip(('x', 'y', 'w', 'h'), (fallback[0]/width, fallback[1]/height, fallback[2]/width, fallback[3]/height), (width, height, width, height)))
    if not all(math.isfinite(val) for val in rect) or rect[2] <= 0 or rect[3] <= 0:
        return fallback
    return rect


def axis_limits(axis, values):
    if values:
        low, high = min(0, min(values)), max(0, max(values))
        span = max(high - low, abs(high) * .2, .001)
        rough = span / 6
        power = 10 ** math.floor(math.log10(rough))
        step = next((factor * power for factor in (1, 2, 2.5, 5, 10) if factor * power >= rough), power * 10)
        low = math.floor(low / step) * step
        high = (math.floor(high / step) + 1) * step
    else:
        low, high, step = 0, 1.2, .2
    low = number(axis, 'c:scaling/c:min', low)
    high = number(axis, 'c:scaling/c:max', high)
    step = number(axis, 'c:majorUnit', step)
    if high <= low or step <= 0:
        return 0, 1.2, .2
    return low, high, max(step, (high-low) / 100)


def _chart_title(chart_root):
    title_el = chart_root.find('c:chart/c:title', NS)
    if title_el is None:
        return ''
    texts = [node.text for node in title_el.findall('.//a:t', NS) if node.text]
    if texts:
        return ''.join(texts).strip()
    val = title_el.findtext('.//c:v', default='', namespaces=NS)
    return val.strip()


def _extract_series(chart, workbook, *, scatter=False):
    series = []
    categories = []
    for index, source in enumerate(chart.findall('c:ser', NS)):
        if scatter:
            cat_values = reference_values(source.find('c:xVal', NS), workbook, numeric=True)
            values = reference_values(source.find('c:yVal', NS), workbook, numeric=True)
        else:
            cat_values = reference_values(source.find('c:cat', NS), workbook)
            values = reference_values(source.find('c:val', NS), workbook, numeric=True)
        if len(cat_values) > len(categories):
            categories = cat_values
        title = source.findtext('c:tx/c:v', namespaces=NS)
        if not title:
            titles = reference_values(source.find('c:tx', NS), workbook)
            title = next((str(item) for item in titles if item is not None), f'Series{index + 1}')
        sp = source.find('c:spPr', NS)
        stroke = line_style(sp, PALETTE[index % len(PALETTE)], 1.3)
        fill_color = color(sp.find('a:solidFill', NS), PALETTE[index % len(PALETTE)]) if sp is not None and sp.find('a:solidFill', NS) is not None else stroke['stroke']
        if fill_color == 'none':
            fill_color = PALETTE[index % len(PALETTE)]
        marker = source.find('c:marker/c:symbol', NS)
        series.append({
            'name': title, 'values': values, 'x_values': cat_values if scatter else None,
            'style': stroke, 'fill': fill_color,
            'marker': marker.get('val') if marker is not None else 'none',
        })
    return series, categories


def _render_legend(root, chart_root, series, width, height, font):
    legend = chart_root.find('c:chart/c:legend', NS)
    if legend is None or not series:
        return
    x, y, w, h = manual_rect(legend, width, height, (width * .78, height * .25, width * .21, height * .5))
    legend_style = legend.find('c:spPr', NS)
    svg_node(root, 'rect', x=x, y=y, width=w, height=h, fill=paint(root, legend_style, 'legend-fill'), **line_style(legend_style))
    size = number(legend, 'c:txPr/a:p/a:pPr/a:defRPr', 800, 'sz') / 100 * 96 / 72
    line_height = min(size * 1.5, h / len(series))
    padding = max(0, (h - line_height * len(series)) / 2)
    for index, item in enumerate(series):
        center_y = y + padding + line_height * (index + .5)
        svg_node(root, 'line', x1=x + 4, y1=center_y, x2=x + min(20, w * .27), y2=center_y, **item['style'])
        svg_node(root, 'text', item['name'], x=x + min(24, w * .32), y=center_y + size * .32, font_family=font, font_size=size, fill='#000000')


def _svg_header(chart_root, width, height):
    root = ET.Element('{' + SVG + '}svg', {'viewBox': f'0 0 {width:g} {height:g}', 'width': f'{width:g}', 'height': f'{height:g}'})
    svg_node(root, 'title', _chart_title(chart_root) or 'Gráfico del libro Excel')
    outer_style = chart_root.find('c:spPr', NS)
    svg_node(root, 'rect', x=.5, y=.5, width=max(0, width - 1), height=max(0, height - 1), fill=paint(root, outer_style, 'outer-fill'), **line_style(outer_style))
    title = _chart_title(chart_root)
    if title:
        svg_node(root, 'text', title, x=width / 2, y=16, text_anchor='middle', font_family='Arial', font_size=11, font_weight='bold', fill='#111827')
    return root


def _render_pie_chart(chart_root, plot, chart, workbook, width, height, doughnut=False):
    root = _svg_header(chart_root, width, height)
    series, categories = _extract_series(chart, workbook)
    if not series:
        return None
    values = []
    for v in series[0]['values']:
        if v is None:
            values.append(0.0)
            continue
        fv = float(v)
        values.append(max(0.0, fv) if math.isfinite(fv) else 0.0)
    total = sum(values)
    if not math.isfinite(total) or total <= 0:
        return None
    cx, cy = width * .42, height * .53
    radius = max(10.0, min(width * .32, height * .36))
    inner = radius * .48 if doughnut else 0.0
    angle = -math.pi / 2
    pie_palette = ['#4472C4', '#ED7D31', '#A5A5A5', '#FFC000', '#5B9BD5', '#70AD47', '#264478', '#9E480E']
    legend_items = []
    for idx, val in enumerate(values):
        cat = str(categories[idx]) if idx < len(categories) and categories[idx] is not None else f'{idx + 1}'
        color_hex = pie_palette[idx % len(pie_palette)]
        legend_items.append({'name': cat, 'style': {'stroke': color_hex, 'stroke_width': 6}})
        if val <= 0:
            continue
        sweep = (val / total) * (2 * math.pi)
        if sweep >= 2 * math.pi - 1e-6:
            svg_node(root, 'circle', cx=cx, cy=cy, r=radius, fill=color_hex, stroke='#ffffff', stroke_width=1)
            if inner > 0:
                svg_node(root, 'circle', cx=cx, cy=cy, r=inner, fill='#ffffff')
        else:
            x1, y1 = cx + radius * math.cos(angle), cy + radius * math.sin(angle)
            x2, y2 = cx + radius * math.cos(angle + sweep), cy + radius * math.sin(angle + sweep)
            large = 1 if sweep > math.pi else 0
            if inner > 0:
                ix1, iy1 = cx + inner * math.cos(angle + sweep), cy + inner * math.sin(angle + sweep)
                ix2, iy2 = cx + inner * math.cos(angle), cy + inner * math.sin(angle)
                d = f'M {x1:g} {y1:g} A {radius:g} {radius:g} 0 {large} 1 {x2:g} {y2:g} L {ix1:g} {iy1:g} A {inner:g} {inner:g} 0 {large} 0 {ix2:g} {iy2:g} Z'
            else:
                d = f'M {cx:g} {cy:g} L {x1:g} {y1:g} A {radius:g} {radius:g} 0 {large} 1 {x2:g} {y2:g} Z'
            svg_node(root, 'path', d=d, fill=color_hex, stroke='#ffffff', stroke_width=1)
        angle += sweep
    _render_legend(root, chart_root, legend_items, width, height, 'Arial')
    return ET.tostring(root, encoding='utf-8')


def _render_cartesian_chart(chart_root, plot, chart, kind, workbook, width, height):
    root = _svg_header(chart_root, width, height)
    is_scatter = kind == 'scatter'
    series, categories = _extract_series(chart, workbook, scatter=is_scatter)
    count = max([len(categories), 1] + [len(item['values']) for item in series])
    if not categories:
        categories = list(range(1, count + 1))

    left, top, plot_width, plot_height = manual_rect(plot, width, height, (width * .13, height * .16, width * .62, height * .62))
    plot_style = plot.find('c:spPr', NS)
    svg_node(root, 'rect', x=left, y=top, width=plot_width, height=plot_height, fill=paint(root, plot_style, 'plot-fill', '#F8FAFC' if kind != 'line' else '#C0C0C0'), **line_style(plot_style, '#808080', 1))

    bar_dir = 'col'
    bar_dir_node = chart.find('c:barDir', NS)
    if bar_dir_node is not None and bar_dir_node.get('val'):
        bar_dir = bar_dir_node.get('val')
    grouping_node = chart.find('c:grouping', NS)
    grouping = grouping_node.get('val', 'clustered') if grouping_node is not None else 'clustered'

    if kind == 'bar' and grouping in ('stacked', 'percentStacked'):
        totals = []
        for idx in range(count):
            pos_sum = sum(max(0.0, s['values'][idx]) for s in series if idx < len(s['values']) and s['values'][idx] is not None)
            neg_sum = sum(min(0.0, s['values'][idx]) for s in series if idx < len(s['values']) and s['values'][idx] is not None)
            totals.extend([100.0 if grouping == 'percentStacked' else pos_sum, neg_sum])
        all_vals = totals
    else:
        all_vals = [value for item in series for value in item['values'] if value is not None]

    axis = plot.find('c:valAx', NS)
    low, high, step = axis_limits(axis, all_vals)
    font_size = number(axis, 'c:txPr/a:p/a:pPr/a:defRPr', 800, 'sz') / 100 * 96 / 72
    font = 'Arial'
    axis_font = axis.find('c:txPr/a:p/a:pPr/a:defRPr/a:latin', NS) if axis is not None else None
    if axis_font is not None:
        font = axis_font.get('typeface', font)
    grid_style = line_style(axis.find('c:majorGridlines/c:spPr', NS) if axis is not None else None)

    horizontal_bars = kind == 'bar' and bar_dir == 'bar'
    if horizontal_bars:
        for index in range(min(101, int(round((high - low) / step)) + 1)):
            value = low + index * step
            x = left + plot_width * (value - low) / (high - low)
            svg_node(root, 'line', x1=x, y1=top, x2=x, y2=top + plot_height, **grid_style)
            svg_node(root, 'text', f'{value:.10g}'.replace('.', ','), x=x, y=top + plot_height + font_size * 1.4, text_anchor='middle', font_family=font, font_size=font_size, fill='#000000')
        for index, category in enumerate(categories):
            y = top + plot_height * (index + .5) / count
            svg_node(root, 'text', category if category is not None else '', x=left - 6, y=y + font_size * .32, text_anchor='end', font_family=font, font_size=font_size, fill='#000000')
    else:
        for index in range(min(101, int(round((high - low) / step)) + 1)):
            value = low + index * step
            y = top + plot_height * (1 - (value - low) / (high - low))
            svg_node(root, 'line', x1=left, y1=y, x2=left + plot_width, y2=y, **grid_style)
            svg_node(root, 'text', f'{value:.10g}'.replace('.', ','), x=left - 6, y=y + font_size * .32, text_anchor='end', font_family=font, font_size=font_size, fill='#000000')
        if is_scatter:
            x_vals = [x for item in series for x in (item['x_values'] or []) if x is not None]
            x_low, x_high, x_step = axis_limits(None, x_vals)
            for index in range(min(11, int(round((x_high - x_low) / x_step)) + 1)):
                val = x_low + index * x_step
                x = left + plot_width * (val - x_low) / (x_high - x_low)
                svg_node(root, 'text', f'{val:.10g}'.replace('.', ','), x=x, y=top + plot_height + font_size * 1.6, text_anchor='middle', font_family=font, font_size=font_size, fill='#000000')
        else:
            for index, category in enumerate(categories):
                x = left + plot_width * (index + .5) / count
                svg_node(root, 'text', category if category is not None else '', x=x, y=top + plot_height + font_size * 1.6, text_anchor='middle', font_family=font, font_size=font_size, fill='#000000')

    defs = svg_node(root, 'defs')
    clip = svg_node(defs, 'clipPath', id='plot-clip')
    svg_node(clip, 'rect', x=left, y=top, width=plot_width, height=plot_height)
    data = svg_node(root, 'g', clip_path='url(#plot-clip)')

    if kind == 'bar':
        n_ser = max(1, len(series))
        if grouping in ('stacked', 'percentStacked'):
            for idx in range(count):
                pos_acc = 0.0
                neg_acc = 0.0
                abs_total = sum(abs(s['values'][idx]) for s in series if idx < len(s['values']) and s['values'][idx] is not None) or 1.0
                for item in series:
                    val = item['values'][idx] if idx < len(item['values']) else None
                    if val is None:
                        continue
                    if grouping == 'percentStacked':
                        val = (val / abs_total) * 100.0
                    base = pos_acc if val >= 0 else neg_acc
                    end = base + val
                    if val >= 0:
                        pos_acc = end
                    else:
                        neg_acc = end
                    if horizontal_bars:
                        band = plot_height / count
                        bh = band * 0.65
                        by = top + idx * band + (band - bh) / 2
                        x0 = left + plot_width * (base - low) / (high - low)
                        x1 = left + plot_width * (end - low) / (high - low)
                        svg_node(data, 'rect', x=min(x0, x1), y=by, width=max(1, abs(x1 - x0)), height=bh, fill=item['fill'])
                    else:
                        band = plot_width / count
                        bw = band * 0.65
                        bx = left + idx * band + (band - bw) / 2
                        y0 = top + plot_height * (1 - (base - low) / (high - low))
                        y1 = top + plot_height * (1 - (end - low) / (high - low))
                        svg_node(data, 'rect', x=bx, y=min(y0, y1), width=bw, height=max(1, abs(y1 - y0)), fill=item['fill'])
        else:
            for idx in range(count):
                band = (plot_height if horizontal_bars else plot_width) / count
                group_span = band * 0.72
                bar_span = group_span / n_ser
                offset0 = (band - group_span) / 2
                for s_idx, item in enumerate(series):
                    val = item['values'][idx] if idx < len(item['values']) else None
                    if val is None:
                        continue
                    zero = max(low, min(high, 0.0))
                    if horizontal_bars:
                        by = top + idx * band + offset0 + s_idx * bar_span
                        x0 = left + plot_width * (zero - low) / (high - low)
                        x1 = left + plot_width * (val - low) / (high - low)
                        svg_node(data, 'rect', x=min(x0, x1), y=by, width=max(1, abs(x1 - x0)), height=max(1, bar_span - 1), fill=item['fill'])
                    else:
                        bx = left + idx * band + offset0 + s_idx * bar_span
                        y0 = top + plot_height * (1 - (zero - low) / (high - low))
                        y1 = top + plot_height * (1 - (val - low) / (high - low))
                        svg_node(data, 'rect', x=bx, y=min(y0, y1), width=max(1, bar_span - 1), height=max(1, abs(y1 - y0)), fill=item['fill'])
    elif kind == 'area':
        base_y = top + plot_height * (1 - (max(low, min(high, 0.0)) - low) / (high - low))
        for item in series:
            segment = []
            for index, value in enumerate(item['values'] + [None]):
                if value is None:
                    if len(segment) >= 2:
                        poly = [(segment[0][0], base_y), *segment, (segment[-1][0], base_y)]
                        svg_node(data, 'polygon', points=' '.join(f'{x:g},{y:g}' for x, y in poly), fill=item['fill'], fill_opacity='0.55', stroke=item['style']['stroke'], stroke_width=item['style']['stroke_width'])
                    segment = []
                    continue
                x = left + plot_width * (index + .5) / count
                y = top + plot_height * (1 - (value - low) / (high - low))
                segment.append((x, y))
    elif is_scatter:
        x_vals = [x for item in series for x in (item['x_values'] or []) if x is not None]
        x_low, x_high, _ = axis_limits(None, x_vals)
        for item in series:
            segment = []
            xs = item['x_values'] or []
            for idx, y_val in enumerate(item['values']):
                x_val = xs[idx] if idx < len(xs) else None
                if x_val is None or y_val is None:
                    if len(segment) >= 2:
                        svg_node(data, 'polyline', points=' '.join(f'{x:g},{y:g}' for x, y in segment), fill='none', **item['style'])
                    segment = []
                    continue
                x = left + plot_width * (x_val - x_low) / (x_high - x_low)
                y = top + plot_height * (1 - (y_val - low) / (high - low))
                segment.append((x, y))
                svg_node(data, 'circle', cx=x, cy=y, r=2.5, fill=item['style']['stroke'])
            if len(segment) >= 2:
                svg_node(data, 'polyline', points=' '.join(f'{x:g},{y:g}' for x, y in segment), fill='none', **item['style'])
    else:
        # Line chart: Gaps remain gaps.
        for item in series:
            segment = []
            for index, value in enumerate(item['values'] + [None]):
                if value is None:
                    if len(segment) >= 2:
                        svg_node(data, 'polyline', points=' '.join(f'{x:g},{y:g}' for x, y in segment), fill='none', **item['style'])
                    segment = []
                    continue
                x = left + plot_width * (index + .5) / count
                y = top + plot_height * (1 - (value - low) / (high - low))
                segment.append((x, y))
                if item['marker'] != 'none':
                    svg_node(data, 'circle', cx=x, cy=y, r=2.5, fill=item['style']['stroke'])

    _render_legend(root, chart_root, series, width, height, font)
    return ET.tostring(root, encoding='utf-8')


def render_chart(chart_root, workbook, width, height):
    plot = chart_root.find('c:chart/c:plotArea', NS)
    if plot is None:
        return None
    for tag, kind in (
        ('c:lineChart', 'line'),
        ('c:barChart', 'bar'),
        ('c:areaChart', 'area'),
        ('c:scatterChart', 'scatter'),
    ):
        chart = plot.find(tag, NS)
        if chart is not None:
            return _render_cartesian_chart(chart_root, plot, chart, kind, workbook, width, height)
    pie = plot.find('c:pieChart', NS)
    if pie is not None:
        return _render_pie_chart(chart_root, plot, pie, workbook, width, height, doughnut=False)
    doughnut = plot.find('c:doughnutChart', NS)
    if doughnut is not None:
        return _render_pie_chart(chart_root, plot, doughnut, workbook, width, height, doughnut=True)
    return None


def render_line_chart(chart_root, workbook, width, height):
    return render_chart(chart_root, workbook, width, height)


def add_chart_layouts(content, workbook, sheets):
    try:
        with ZipFile(BytesIO(bytes(content))) as archive:
            by_lower = {name.lower(): name for name in archive.namelist()}
            wb_member = by_lower.get('xl/workbook.xml')
            if not wb_member:
                return
            parts = relationships(archive, wb_member, by_lower)
            metadata = {sheet['name']: sheet['layout'] for sheet in sheets}
            workbook_xml = ET.fromstring(archive.read(wb_member))
            for sheet in workbook_xml.findall('s:sheets/s:sheet', NS):
                layout = metadata.get(sheet.get('name'))
                part = parts.get(sheet.get('{' + NS['r'] + '}id'))
                if layout is None or not part or part not in archive.namelist():
                    continue
                try:
                    targets = relationships(archive, part, by_lower)
                    drawings = ET.fromstring(archive.read(part)).findall('s:drawing', NS)
                except (KeyError, ET.ParseError):
                    continue
                for drawing in drawings:
                    path = targets.get(drawing.get('{' + NS['r'] + '}id'))
                    if not path:
                        continue
                    try:
                        charts = relationships(archive, path, by_lower)
                        anchors = ET.fromstring(archive.read(path))
                    except (KeyError, ET.ParseError):
                        continue
                    for anchor in anchors:
                        reference = anchor.find('.//c:chart', NS)
                        if reference is None:
                            continue
                        chart_part = charts.get(reference.get('{' + NS['r'] + '}id'))
                        if not chart_part:
                            continue
                        try:
                            rect = anchor_rect(anchor, layout)
                            if not rect:
                                continue
                            rendered = render_chart(ET.fromstring(archive.read(chart_part)), workbook, rect['width'], rect['height'])
                            if rendered:
                                layout['charts'].append({**rect, 'src': 'data:image/svg+xml;base64,' + base64.b64encode(rendered).decode('ascii'), 'description': 'Gráfico de mediciones del Excel original'})
                        except (KeyError, ValueError, TypeError, ZeroDivisionError, ET.ParseError):
                            continue
    except (BadZipFile, KeyError, ValueError, TypeError, ET.ParseError):
        return
