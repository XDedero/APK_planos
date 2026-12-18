"""Cloud proxy + offline read cache for spare parts inventory in Android runtime."""
import json
from pathlib import Path
from urllib.parse import urlencode
from uuid import uuid4

from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_POST

from mobileApp.authorization import is_administrator
from mobileApp.models import ButtonCategory

from . import cloud, engine


def cache_path(directory=None):
    base = directory or engine.active_directory
    if base is None:
        return None
    return Path(base) / 'spare-parts.json'


def invalidate_cache(directory=None):
    path = cache_path(directory)
    if path is not None:
        path.unlink(missing_ok=True)


def _write_cache(data, directory=None):
    path = cache_path(directory)
    if path is None:
        return
    temporary = path.with_name('spare-parts-' + uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_cache(directory=None):
    path = cache_path(directory)
    if path is None:
        return None
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def _filter_cached_parts(data, params):
    parts = [dict(part) for part in (data.get('parts') or [])]
    query = ' '.join((params.get('q') or '').split()).casefold()
    if query:
        parts = [
            part for part in parts
            if query in (part.get('name') or '').casefold()
            or query in (part.get('code') or '').casefold()
            or query in (part.get('description') or '').casefold()
            or query in (part.get('category_name') or '').casefold()
        ]
    mandatory = (params.get('mandatory') or '').strip()
    if mandatory == 'required':
        parts = [part for part in parts if part.get('is_mandatory')]
    elif mandatory == 'optional':
        parts = [part for part in parts if not part.get('is_mandatory')]

    filter_category = (params.get('filter_category') or '').strip()
    if filter_category == 'none':
        parts = [part for part in parts if not part.get('category_id')]
    elif filter_category:
        parts = [part for part in parts if str(part.get('category_id') or '') == filter_category]

    stock_state = (params.get('stock_state') or '').strip()
    if stock_state == 'low':
        parts = [part for part in parts if part.get('is_low_stock')]
    elif stock_state == 'out':
        parts = [part for part in parts if part.get('stock') == 0]

    preferred = (params.get('category_id') or '').strip()
    for part in parts:
        part['category_match'] = bool(preferred and part.get('category_id') and str(part['category_id']) == preferred)
    parts.sort(key=lambda part: (
        0 if part['category_match'] else 1,
        (part.get('name') or '').casefold(),
        int(part.get('id') or 0),
    ))
    categories = data.get('categories') or [
        {'id': str(cat.pk), 'name': cat.name}
        for cat in ButtonCategory.objects.order_by('name', 'pk')
    ]
    all_parts = data.get('parts') or []
    return {
        'parts': parts,
        'categories': categories,
        'can_manage': bool(data.get('can_manage')),
        'summary': data.get('summary') or {
            'total': len(all_parts),
            'mandatory': sum(1 for p in all_parts if p.get('is_mandatory')),
            'low_stock': sum(1 for p in all_parts if p.get('is_low_stock')),
        },
    }


def _json_body(request):
    if not request.body:
        return {}
    try:
        data = json.loads(request.body.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


@require_GET
def spare_parts_list(request):
    if not request.user.is_authenticated or not request.user.is_active:
        return JsonResponse({'error': 'Inicia sesión.'}, status=401)
    params = {}
    for key in ('q', 'category_id', 'filter_category', 'mandatory', 'stock_state'):
        val = request.GET.get(key)
        if val:
            params[key] = val
    endpoint = '/spare-parts' + (('?' + urlencode(params)) if params else '')
    try:
        data = cloud.request(endpoint, timeout=8)
        if not any(k in params for k in ('q', 'filter_category', 'mandatory', 'stock_state')):
            unfiltered = dict(data)
            if 'category_id' in params:
                parts = [dict(part) for part in (data.get('parts') or [])]
                for part in parts:
                    part['category_match'] = False
                parts.sort(key=lambda part: ((part.get('name') or '').casefold(), int(part.get('id') or 0)))
                unfiltered['parts'] = parts
            _write_cache(unfiltered)
        return JsonResponse(data)
    except cloud.CloudError as exc:
        if exc.status in (401, 403):
            return JsonResponse({'error': str(exc)}, status=exc.status)
        cached = _read_cache()
        if cached is None:
            return JsonResponse({'error': str(exc)}, status=exc.status)
        return JsonResponse(_filter_cached_parts(cached, params))


@require_POST
def manage_spare_part(request):
    if not request.user.is_authenticated or not request.user.is_active:
        return JsonResponse({'error': 'Inicia sesión.'}, status=401)
    if not is_administrator(request.user):
        return JsonResponse({'error': 'Solo los administradores pueden modificar el inventario de repuestos.'}, status=403)
    data = _json_body(request)
    if data is None:
        return JsonResponse({'error': 'Datos no válidos.'}, status=400)
    try:
        result = cloud.request('/spare-parts/manage', data, timeout=10)
    except cloud.CloudError as exc:
        return JsonResponse({'error': str(exc)}, status=exc.status)
    invalidate_cache()
    return JsonResponse(result)


@require_POST
def adjust_spare_part_stock(request, part_id):
    if not request.user.is_authenticated or not request.user.is_active:
        return JsonResponse({'error': 'Inicia sesión.'}, status=401)
    if not is_administrator(request.user):
        return JsonResponse({'error': 'Solo los administradores pueden ajustar el stock de repuestos.'}, status=403)
    data = _json_body(request)
    if data is None:
        return JsonResponse({'error': 'Datos no válidos.'}, status=400)
    try:
        result = cloud.request(f'/spare-parts/{int(part_id)}/adjust', data, timeout=10)
    except cloud.CloudError as exc:
        return JsonResponse({'error': str(exc)}, status=exc.status)
    invalidate_cache()
    return JsonResponse(result)


@require_GET
def spare_part_movements(request, part_id):
    if not request.user.is_authenticated or not request.user.is_active:
        return JsonResponse({'error': 'Inicia sesión.'}, status=401)
    if not is_administrator(request.user):
        return JsonResponse({'error': 'Solo los administradores pueden consultar el historial de movimientos.'}, status=403)
    try:
        result = cloud.request(f'/spare-parts/{int(part_id)}/movements', timeout=8)
    except cloud.CloudError as exc:
        return JsonResponse({'error': str(exc)}, status=exc.status)
    return JsonResponse(result)
