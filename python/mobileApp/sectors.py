"""Optional regions stored as part of the drawing, including portable projects."""
import json
import math
from uuid import UUID

from django.core.exceptions import ValidationError

from .button_descriptions import clean_color

MAX_SECTORS = 200
MAX_POINTS = 5000
EPSILON = 1e-9


def turn(a, b, p):
    return (b[0] - a[0]) * (p[1] - a[1]) - (b[1] - a[1]) * (p[0] - a[0])


def on_segment(a, b, p):
    return abs(turn(a, b, p)) <= EPSILON and all(
        min(start, end) - EPSILON <= coordinate <= max(start, end) + EPSILON
        for start, end, coordinate in zip(a, b, p)
    )


def edges(points):
    return list(zip(points, points[1:] + points[:1]))


def simple_polygon(points):
    if len({tuple(point) for point in points}) != len(points):
        return False
    segments = edges(points)
    if abs(sum(a[0] * b[1] - b[0] * a[1] for a, b in segments)) <= EPSILON:
        return False
    for index, (a, b) in enumerate(segments):
        previous = points[index - 1]
        if on_segment(previous, a, b) or on_segment(a, b, previous):
            return False
        for other in range(index + 2, len(segments)):
            if index == 0 and other == len(segments) - 1:
                continue
            c, d = segments[other]
            if any((on_segment(a, b, c), on_segment(a, b, d), on_segment(c, d, a), on_segment(c, d, b))):
                return False
            if (turn(a, b, c) * turn(a, b, d) < 0 and turn(c, d, a) * turn(c, d, b) < 0):
                return False
    return True


def contains_point(sector, x, y):
    angle = math.radians(sector['rotation'])
    dx, dy = x - sector['x'], y - sector['y']
    cosine, sine = math.cos(angle), math.sin(angle)
    px = (dx * cosine + dy * sine) / sector['width']
    py = (-dx * sine + dy * cosine) / sector['height']
    shape = sector['shape']
    if shape == 'circle':
        return px * px + py * py <= .25 + EPSILON
    if shape == 'brush':
        radius = sector['brush_size'] / 2
        for stroke in sector['strokes']:
            for a, b in zip(stroke, stroke[1:] or stroke):
                sx, sy = b[0] - a[0], b[1] - a[1]
                length_squared = sx * sx + sy * sy
                fraction = ((px - a[0]) * sx + (py - a[1]) * sy) / length_squared if length_squared else 0
                fraction = max(0, min(1, fraction))
                if math.hypot(px - a[0] - fraction * sx, py - a[1] - fraction * sy) <= radius + EPSILON:
                    return True
        return False
    if shape in ('square', 'rectangle'):
        return abs(px) <= .5 + EPSILON and abs(py) <= .5 + EPSILON
    points = sector['points'] if shape == 'polygon' else [[0, -.5], [.5, .5], [-.5, .5]]
    inside = False
    for a, b in edges(points):
        if on_segment(a, b, (px, py)):
            return True
        if (a[1] > py) != (b[1] > py) and px < a[0] + (py - a[1]) * (b[0] - a[0]) / (b[1] - a[1]):
            inside = not inside
    return inside


def button_sector(sectors, identifier, page):
    if identifier is None or identifier == '':
        return None
    try:
        identifier = str(UUID(identifier))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValidationError('Seleccione un sector válido.') from exc
    sector = next((row for row in sectors if row['id'] == identifier and row['page'] == page), None)
    if sector is None:
        raise ValidationError('El sector seleccionado no existe en esta página del plano.')
    return sector


class SectorPermissionDenied(ValidationError):
    """Raised when a sector-scoped editor attempts to place a button outside their granted sector."""


def check_sector_permission(user, plan, sector_id):
    from .authorization import plan_edit_grant

    level, allowed = plan_edit_grant(user, plan)
    if level in ('add', 'full'):
        return
    if level != 'sector':
        raise SectorPermissionDenied('Tu permiso sobre este plano no incluye esta acción.')
    if not plan.draft_of_id and not plan.auto_save:
        raise SectorPermissionDenied('Abre el plano en edición para agregar botones en tu sector.')
    from .plan_drafts import PERMISSION_CHANGED
    if plan.draft_version == PERMISSION_CHANGED:
        raise SectorPermissionDenied('Tu permiso sobre este plano cambió. Reabre el plano para trabajar con el permiso actual.')
    try:
        requested = str(UUID(sector_id)) if sector_id else ''
    except (ValueError, TypeError, AttributeError):
        requested = ''
    if requested != allowed:
        sectors = (plan.draft_of.sectors if plan.draft_of_id else plan.sectors) or []
        sector = next((row for row in sectors if row.get('id') == allowed), None)
        name = sector['name'] if sector else allowed
        raise SectorPermissionDenied(f'Solo tienes permiso para agregar botones en el sector «{name}».')


def validate_button_sector(plan, identifier, page, position, *, view_box=None):
    sector = button_sector(plan.sectors, identifier, page)
    if sector is None:
        return identifier
    x, y = position
    if view_box is None:
        width, height = (plan.pages[page - 1][key] for key in ('width', 'height'))
        x *= width
        y *= height
    else:
        left, top, width, height = view_box
        x -= left
        y -= top
    unit = max(width, height) / 1000
    if not contains_point(sector, x / unit, y / unit):
        raise ValidationError(f'Coloque el botón dentro del sector «{sector["name"]}».')
    return sector['id']


def valid_point(point):
    return isinstance(point, list) and len(point) == 2 and all(
        type(n) in (int, float) and -.5 <= n <= .5 for n in point
    )


def clean_sectors(value, *, pages=None, allow_legacy_polygons=True):
    if not isinstance(value, list) or len(value) > MAX_SECTORS:
        raise ValidationError('Un plano admite hasta 200 sectores.')
    result, identifiers, total_points = [], set(), 0
    for item in value:
        if not isinstance(item, dict):
            raise ValidationError('El sector no es válido.')
        try:
            identifier = str(UUID(item.get('id', '')))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValidationError('El identificador del sector no es válido.') from exc
        if identifier in identifiers:
            raise ValidationError('No se puede repetir el identificador de un sector.')
        identifiers.add(identifier)
        name = item.get('name')
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 120:
            raise ValidationError('Escriba un nombre de sector de hasta 120 caracteres.')
        shape = item.get('shape')
        if shape not in ('circle', 'square', 'rectangle', 'triangle', 'brush', 'polygon'):
            raise ValidationError('Elija una forma válida para el sector.')
        color = clean_color(item.get('color'))
        if not color:
            raise ValidationError('Elija un color para el sector.')
        page = item.get('page', 1)
        if type(page) is not int or page < 1 or (pages is not None and page > pages):
            raise ValidationError('La página del sector no existe en este plano.')
        row = dict(id=identifier, name=name.strip(), shape=shape, color=color, page=page)
        created_by = item.get('created_by')
        if isinstance(created_by, str) and created_by.strip():
            row['created_by'] = created_by.strip()[:150]
        for key, lower, upper in [('x', 0, 1000), ('y', 0, 1000), ('width', 1, 2000),
                                  ('height', 1, 2000), ('rotation', -360, 360)]:
            number = item.get(key)
            if type(number) not in (int, float) or not math.isfinite(number) or not lower <= number <= upper:
                raise ValidationError('La posición, rotación o tamaño del sector no es válido.')
            row[key] = number
        if shape == 'brush':
            size, strokes = item.get('brush_size'), item.get('strokes')
            if type(size) not in (int, float) or not math.isfinite(size) or not .001 <= size <= 2:
                raise ValidationError('El tamaño del pincel no es válido.')
            if not isinstance(strokes, list) or not strokes or len(strokes) > 500:
                raise ValidationError('Dibuje al menos un trazo para el sector.')
            for stroke in strokes:
                if not isinstance(stroke, list) or not stroke:
                    raise ValidationError('El trazo del sector no es válido.')
                total_points += len(stroke)
                if total_points > MAX_POINTS:
                    raise ValidationError('El plano supera los 5.000 puntos de pincel. Simplifique los trazos.')
                for point in stroke:
                    if not valid_point(point):
                        raise ValidationError('El trazo del sector contiene coordenadas no válidas.')
            row.update(brush_size=size, strokes=strokes)
        elif shape == 'polygon':
            points = item.get('points')
            valid_counts = (6, 8) if allow_legacy_polygons else (8,)
            if not isinstance(points, list) or len(points) not in valid_counts or not all(map(valid_point, points)) or not simple_polygon(points):
                raise ValidationError('Marque ocho puntos distintos en el orden del contorno, sin cruzar los lados.')
            row['points'] = points
        result.append(row)
    if len(json.dumps(result)) > 1024 * 1024:
        raise ValidationError('Los sectores superan el tamaño permitido.')
    return result
