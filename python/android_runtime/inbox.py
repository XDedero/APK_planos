"""Render the shared inbox locally and persist unsent reports per account."""
import copy
from datetime import date, datetime
from html import unescape
import json
import logging
from pathlib import Path
import re
import threading
import time
from urllib.parse import urlencode
from uuid import uuid4

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.paginator import Paginator
from django.db import DatabaseError, connections, transaction
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.template.loader import get_template, render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from mobileApp.authorization import is_administrator
from mobileApp.company_brand import brand_context
from mobileApp.maintenance_storage import prepared_images
from mobileApp.models import DefectRepair, MaintenanceNotification, Motor, PdfMarker, ResolvedDefect
from mobileApp.pwa import asset_version
from . import cloud, engine
from .hooks import html_response
from .models import PendingOperation

_cache_lock = threading.Lock()
_dismiss_epoch = 0
_dismissed_recently = {}
_logger = logging.getLogger(__name__)


def _non_empty_uploads(files):
    return [f for f in files if not (getattr(f, 'size', 0) == 0 and getattr(f, 'name', '') in ('', 'documento'))]


def prepare_item(item, user_pk=None, *, is_admin=False):
    for field in ('day', 'last_maintenance', 'due_date'):
        value = item.get(field)
        if isinstance(value, str) and value:
            item[field] = date.fromisoformat(value)
    if item.get('latest') and isinstance(item['latest'].get('performed_on'), str) and item['latest']['performed_on']:
        item['latest']['performed_on'] = date.fromisoformat(item['latest']['performed_on'])
    if item.get('latest'):
        item['latest'].setdefault('used_parts', [])
    item.setdefault('button_category_id', '')
    item.setdefault('button_category_name', '')
    if user_pk is not None:
        is_resp = (
            item.get('is_responsible') is True
            or (
                'is_responsible' not in item
                and bool(
                    item.get('can_submit')
                    or item.get('awaiting_review')
                    or item.get('needs_supervisor')
                )
            )
        )
        if is_resp:
            item['responsible_id'] = user_pk
        elif 'is_responsible' in item or item.get('kind') in ('alert', 'reminder', 'retry'):
            item['responsible_id'] = None
    if item.get('repair'):
        repair = item['repair']
        if isinstance(repair.get('performed_on'), str) and repair['performed_on']:
            repair['performed_on'] = date.fromisoformat(repair['performed_on'])
        repair.setdefault('pk', repair['id'])
        repair['assigned_by_id'] = user_pk if repair.get('assigned_by_me') else None
        repair.setdefault('active_parts', [])
        evidence = repair.get('evidence') or []
        repair['repair_photos'] = [photo for photo in evidence if not photo.get('maintenance')]
        repair['maintenance_photos'] = [photo for photo in evidence if photo.get('maintenance')]
        item['can_review_repair'] = bool(repair.get('can_review_me') or repair.get('assigned_by_me'))
        if 'can_decline_repair' in item:
            item['can_decline_repair'] = bool(item['can_decline_repair'])
        elif 'can_decline_me' in repair:
            item['can_decline_repair'] = bool(repair['can_decline_me'])
        else:
            # Backward-compatible fallback for older cached snapshots before edge update
            item['can_decline_repair'] = bool(
                is_admin and item.get('kind') == 'repair'
                and not repair.get('assigned_by_me') and repair.get('status') != 'done'
            )
    item['can_confirm_defect'] = bool(item.get('can_confirm_defect'))
    if item.get('kind') == 'defect' and not item.get('button_deleted'):
        item['dismissible'] = not item['can_confirm_defect']
        item['can_dismiss'] = item['dismissible']
    else:
        item['dismissible'] = bool(item.get('dismissible', item.get('can_dismiss')))
    try:
        item['get_kind_display'] = MaintenanceNotification.Kind(item['kind']).label
    except ValueError:
        item['get_kind_display'] = 'Notificación'


def _parse_iso_datetime(value):
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace('Z', '+00:00') if value.endswith('Z') else value)
        except ValueError:
            return value
    return value


def delivery_events(data):
    template = get_template('mobileApp/maintenance_notice_text.html')
    items = {str(item['pk']): item for item in data.get('items', [])}
    reviews_by_pk = {
        str(report.get('pk')): report
        for report in data.get('reviews', [])
        if isinstance(report, dict) and report.get('pk') is not None
    }
    # The snapshot appends each review and its corresponding event in the same order.
    reviews = iter(data.get('reviews', []))
    for event in data.get('events', []):
        if event['kind'] == 'review':
            report = (
                reviews_by_pk.get(str(event['report_pk']))
                if event.get('report_pk') is not None else None
            )
            if report is None:
                report = next(reviews, None)
            if report is None:
                continue
            report['created_at'] = _parse_iso_datetime(report.get('created_at'))
            context = {'report': report}
        else:
            item = items.get(event['id'].split(':', 1)[0])
            if item is None:
                continue
            prepare_item(item)
            context = {'item': item}
        title = unescape(template.render({**context, 'heading': True}).strip())
        paragraphs = template.render({**context, 'notification': True}).split('</p>')
        body = '\n'.join(text for part in paragraphs if (text := unescape(strip_tags(part)).strip()))
        yield {'id': event['id'], 'kind': event['kind'], 'title': title, 'body': body}


def cache_path(directory=None):
    base = directory or engine.active_directory
    return Path(base) / 'inbox.json'


def _dir_key(directory=None):
    base = directory or engine.active_directory
    return str(Path(base).resolve()) if base is not None else ''


def current_dismiss_epoch():
    with _cache_lock:
        return _dismiss_epoch


def read_local_inbox(directory=None):
    base = directory or engine.active_directory
    if base is None:
        return {}
    path = cache_path(base)
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_local_inbox(data, directory=None):
    path = cache_path(directory)
    temporary = path.with_name('inbox-' + uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def pending_dismiss_ids(directory=None):
    base = directory or engine.active_directory
    if base is None:
        return set()
    active = engine.active_directory
    if active is None or Path(base).resolve() != Path(active).resolve():
        return set()
    db_name = connections['default'].settings_dict.get('NAME')
    if not db_name or Path(db_name).resolve() != (Path(base).resolve() / 'db.sqlite3'):
        return set()
    try:
        rows = PendingOperation.objects.filter(kind='inbox_dismiss', state__in=['pending', 'uploading']).values_list('payload', flat=True)
        return {str(payload['notice_id']) for payload in rows if isinstance(payload, dict) and payload.get('notice_id') is not None}
    except DatabaseError:
        return set()


def _recently_dismissed_ids_locked(directory=None, epoch_before=None):
    key = _dir_key(directory)
    bucket = _dismissed_recently.get(key)
    if not bucket:
        return set()
    now = time.monotonic()
    stale = [nid for nid, (_, ts) in bucket.items() if now - ts > 60]
    for nid in stale:
        del bucket[nid]
    if not bucket:
        _dismissed_recently.pop(key, None)
        return set()
    if epoch_before is None:
        return set(bucket.keys())
    return {nid for nid, (epoch, _) in bucket.items() if epoch > epoch_before}


def _filter_snapshot_locked(data, *, directory=None, epoch_before=None, extra_excluded=None):
    if not isinstance(data, dict) or not data:
        return {}
    excluded = pending_dismiss_ids(directory) | _recently_dismissed_ids_locked(directory, epoch_before=epoch_before)
    if extra_excluded:
        excluded |= {str(item) for item in extra_excluded}
    filtered = copy.deepcopy(data)
    filtered['items'] = [
        item for item in filtered.get('items', [])
        if item.get('kind') != 'update' and (not excluded or str(item.get('pk')) not in excluded)
    ]
    filtered['events'] = [
        ev for ev in filtered.get('events', [])
        if ev.get('kind') != 'update' and (
            ev.get('kind') == 'review' or not excluded or str(ev.get('id', '')).split(':', 1)[0] not in excluded
        )
    ]
    return filtered


def filter_snapshot(data, *, directory=None, epoch_before=None, extra_excluded=None):
    with _cache_lock:
        return _filter_snapshot_locked(data, directory=directory, epoch_before=epoch_before, extra_excluded=extra_excluded)


def save_remote_snapshot(data, *, directory=None, epoch_before=None):
    with _cache_lock:
        filtered = _filter_snapshot_locked(data, directory=directory, epoch_before=epoch_before)
        write_local_inbox(filtered, directory)
        return filtered


def remove_local_notice(identifier, directory=None):
    global _dismiss_epoch
    notice_id = str(identifier)
    with _cache_lock:
        _dismiss_epoch += 1
        key = _dir_key(directory)
        if key:
            _dismissed_recently.setdefault(key, {})[notice_id] = (_dismiss_epoch, time.monotonic())
        cached = read_local_inbox(directory)
        if not cached:
            return
        cached['items'] = [item for item in cached.get('items', []) if str(item.get('pk')) != notice_id]
        cached['events'] = [
            ev for ev in cached.get('events', [])
            if ev.get('kind') == 'review' or str(ev.get('id', '')).split(':', 1)[0] != notice_id
        ]
        write_local_inbox(cached, directory)


def remove_local_review(report_id, directory=None):
    target_id = str(report_id)
    with _cache_lock:
        cached = read_local_inbox(directory)
        if not cached:
            return
        reviews = cached.get('reviews', [])
        removed_indexes = {idx for idx, r in enumerate(reviews) if str(r.get('pk')) == target_id}
        if not removed_indexes:
            return
        cached['reviews'] = [r for idx, r in enumerate(reviews) if idx not in removed_indexes]
        review_cursor = 0
        kept_events = []
        for ev in cached.get('events', []):
            if ev.get('kind') == 'review':
                if review_cursor not in removed_indexes:
                    kept_events.append(ev)
                review_cursor += 1
            else:
                kept_events.append(ev)
        cached['events'] = kept_events
        write_local_inbox(cached, directory)


def remove_local_repair(repair_id, directory=None):
    target_id = str(repair_id)
    with _cache_lock:
        cached = read_local_inbox(directory)
        if not cached:
            return
        removed_ids = {str(item.get('pk')) for item in cached.get('items', []) if str(item.get('repair_id')) == target_id}
        if not removed_ids:
            return
        cached['items'] = [item for item in cached.get('items', []) if str(item.get('pk')) not in removed_ids]
        cached['events'] = [
            ev for ev in cached.get('events', [])
            if ev.get('kind') == 'review' or str(ev.get('id', '')).split(':', 1)[0] not in removed_ids
        ]
        write_local_inbox(cached, directory)


def mark_local_notice_awaiting_review(notification_id, directory=None):
    target_id = str(notification_id)
    with _cache_lock:
        cached = read_local_inbox(directory)
        if not cached:
            return False
        changed = False
        for item in cached.get('items', []):
            if str(item.get('pk')) == target_id:
                item['awaiting_review'] = True
                item['can_submit'] = False
                item['is_responsible'] = True
                changed = True
        if changed:
            write_local_inbox(cached, directory)
        return changed


def mark_local_repair_status(repair_id, status, *, message=None, feedback=None, directory=None):
    target_id = str(repair_id)
    with _cache_lock:
        cached = read_local_inbox(directory)
        if not cached:
            return False
        changed = False
        for item in cached.get('items', []):
            repair = item.get('repair')
            if str(item.get('repair_id')) != target_id and (not isinstance(repair, dict) or str(repair.get('id')) != target_id):
                continue
            if item.get('kind') == 'inspect' and status == 'open':
                continue
            if isinstance(repair, dict):
                repair['status'] = status
                if feedback is not None:
                    repair['repair_feedback'] = feedback
                changed = True
            if message is not None:
                item['message'] = message
                changed = True
        if changed:
            write_local_inbox(cached, directory)
        return changed


def remove_local_inspect(repair_id, directory=None):
    target_id = str(repair_id)
    with _cache_lock:
        cached = read_local_inbox(directory)
        if not cached:
            return
        removed_ids = {
            str(item.get('pk')) for item in cached.get('items', [])
            if item.get('kind') == 'inspect' and str(item.get('repair_id')) == target_id
        }
        if not removed_ids:
            return
        cached['items'] = [item for item in cached.get('items', []) if str(item.get('pk')) not in removed_ids]
        cached['events'] = [
            ev for ev in cached.get('events', [])
            if ev.get('kind') == 'review' or str(ev.get('id', '')).split(':', 1)[0] not in removed_ids
        ]
        write_local_inbox(cached, directory)


def _action_json_response(request, *, message_text, status=200):
    messages.success(request, message_text)
    cached = read_local_inbox()
    html = render_to_string(
        'mobileApp/maintenance_inbox_content.html',
        _build_inbox_context(request, cached),
        request=request,
    )
    return JsonResponse({
        'url': reverse('notifications'),
        'revision': cached.get('revision', ''),
        'html': html,
        'synced': False,
    }, status=status)


def _build_inbox_context(request, raw_data, *, page_number=None, review_page_number=None):
    from mobileApp.tenant_runtime import offline_user_id

    data = filter_snapshot(raw_data)
    admin = is_administrator(request.user)
    queued = {row.entity for row in PendingOperation.objects.filter(kind='maintenance', state__in=['pending', 'uploading'])}
    queued_repairs = {row.entity for row in PendingOperation.objects.filter(kind='repair', state__in=['pending', 'uploading'])}
    for item in data.get('items', []):
        prepare_item(item, request.user.pk, is_admin=admin)
        if 'notice:' + str(item['pk']) in queued:
            item['awaiting_review'] = True
            item['responsible_id'] = request.user.pk
        if item.get('repair') and 'repair:' + str(item['repair']['id']) in queued_repairs:
            item['repair']['status'] = 'review'
            item['message'] = 'Arreglo guardado en este dispositivo. Se enviará cuando haya conexión.'
    for report in data.get('reviews', []):
        report['created_at'] = _parse_iso_datetime(report.get('created_at'))
        report.setdefault('active_parts', [])
    return {
        'page': Paginator(data.get('items', []), 25).get_page(page_number),
        'review_page': Paginator(data.get('reviews', []), 25).get_page(review_page_number),
        'can_reply': admin,
        'inbox_revision': data.get('revision', ''),
        'inbox_user_id': offline_user_id(request),
        'inbox_cached': bool(raw_data),
        'asset_version': asset_version(),
        **brand_context(),
    }


def refresh():
    with _cache_lock:
        epoch_before = _dismiss_epoch
        cached = read_local_inbox()
    if cached and not cloud.request('/inbox/changes?revision=' + cached['revision'], timeout=12)['changed']:
        return cached
    data = cloud.request('/inbox', timeout=25)
    return save_remote_snapshot(data, epoch_before=epoch_before)


def download_inbox():
    try:
        return refresh(), ''
    except cloud.CloudError as exc:
        if exc.status in (401, 403):
            return {}, str(exc)
        return read_local_inbox(), str(exc)


@require_GET
def notifications(request):
    partial = request.GET.get('partial') == '1'
    if not request.user.is_authenticated:
        if partial:
            return HttpResponse(status=401)
        return redirect('index')
    data = read_local_inbox()
    template = 'mobileApp/maintenance_inbox_content.html' if partial else 'mobileApp/maintenance_inbox.html'
    response = render(request, template, _build_inbox_context(
        request, data, page_number=request.GET.get('page'), review_page_number=request.GET.get('revision'),
    ))
    return response if partial else html_response(response)


@require_GET
def sync(request):
    if not request.user.is_authenticated:
        return HttpResponse(status=401)
    with _cache_lock:
        epoch_before = _dismiss_epoch
        cached = read_local_inbox()
    local_revision = cached.get('revision', '')
    client_revision = request.GET.get('revision', '')
    page_number = request.GET.get('page')
    review_page_number = request.GET.get('review_page')
    try:
        if local_revision:
            changed = cloud.request('/inbox/changes?' + urlencode({'revision': local_revision}), timeout=12)['changed']
            if not changed:
                if client_revision == local_revision:
                    return JsonResponse({'changed': False, 'revision': local_revision})
                html = render_to_string(
                    'mobileApp/maintenance_inbox_content.html',
                    _build_inbox_context(request, cached, page_number=page_number, review_page_number=review_page_number),
                    request=request,
                )
                return JsonResponse({'changed': True, 'revision': local_revision, 'html': html})
        remote = cloud.request('/inbox', timeout=25)
        data = save_remote_snapshot(remote, epoch_before=epoch_before)
        html = render_to_string(
            'mobileApp/maintenance_inbox_content.html',
            _build_inbox_context(request, data, page_number=page_number, review_page_number=review_page_number),
            request=request,
        )
        return JsonResponse({'changed': True, 'revision': data.get('revision', ''), 'html': html})
    except cloud.CloudError as exc:
        _logger.warning('Inbox sync failed (%s): %s', exc.status, exc)
        if exc.status in (401, 403):
            return JsonResponse({'error': str(exc)}, status=exc.status)
        return JsonResponse({'changed': False, 'offline': True, 'error': str(exc), 'revision': local_revision})


@require_GET
def changes(request):
    if not request.user.is_authenticated:
        return HttpResponse(status=401)
    if request.GET.get('revision') is None:
        return JsonResponse({'changed': True})
    try:
        return JsonResponse(cloud.request('/inbox/changes?' + urlencode({'revision': request.GET['revision']}), timeout=12))
    except cloud.CloudError as exc:
        return JsonResponse({'error': str(exc)}, status=exc.status)


@require_http_methods(['GET', 'POST'])
def compose(request):
    from mobileApp.authorization import is_administrator
    from mobileApp.notification_views import AnnouncementForm

    if not is_administrator(request.user):
        return HttpResponse('Solo los administradores pueden crear notificaciones.', status=403)
    try:
        users = cloud.request('/directory', timeout=8)['users']
        catalog = {str(user['id']): (user, ' '.join([user['first_name'], user['last_name']]).strip() or user['username'])
                   for user in users}
        form = AnnouncementForm(catalog, request.POST if request.method == 'POST' else None)
        if request.method == 'POST' and form.is_valid():
            result = cloud.request('/inbox/announce', form.cleaned_data, timeout=15)
            messages.success(request, f"Notificación enviada a {result['count']} usuario(s).")
            return JsonResponse({'url': reverse('compose_announcement')})
    except cloud.CloudError as exc:
        if request.method == 'POST':
            return JsonResponse({'error': str(exc)}, status=exc.status)
        return HttpResponse(str(exc), status=exc.status)
    if request.method == 'POST':
        return JsonResponse({'error': 'Revisa el mensaje y selecciona los destinatarios.'}, status=400)
    return html_response(render(request, 'mobileApp/compose_announcement.html', {
        'form': form, 'asset_version': asset_version(), **brand_context(),
    }))


@require_POST
def submit(request, notification_id):
    from mobileApp.maintenance_assignments import can_report
    from mobileApp.spare_parts import parse_parts_payload
    from .publication import schedule, synchronize

    if not can_report(request.user):
        return JsonResponse({'error': 'No puedes enviar esta mantención.'}, status=403)
    title = request.POST.get('title', '').strip()
    description = request.POST.get('description', '').strip()
    try:
        if not 1 <= len(title) <= 120 or len(description) > 2000:
            raise ValidationError('Ingresa un título de hasta 120 caracteres y una descripción de hasta 2.000.')
        used_parts = parse_parts_payload(request.POST.get('used_parts'))
        photos = prepared_images(_non_empty_uploads(request.FILES.getlist('images')))
        identity = engine.online_session()['user']
        entity = 'notice:' + str(notification_id)
        with transaction.atomic():
            if PendingOperation.objects.filter(kind='maintenance', entity=entity, state__in=['pending', 'uploading']).exists():
                raise ValidationError('Este informe ya está pendiente de envío.')
            paths = []
            try:
                for photo in photos:
                    paths.append(default_storage.save(f'reports/{uuid4().hex}.jpg', ContentFile(photo)))
                operation = PendingOperation.objects.create(entity=entity, kind='maintenance', payload={
                    'notice_id': notification_id, 'title': title, 'description': description, 'images': paths,
                    'used_parts': [{'spare_part_id': pid, 'quantity': qty} for pid, qty in used_parts],
                    'company_id': identity['company_id'], 'principal_id': identity['principal_id'],
                })
            except Exception:
                for path in paths:
                    default_storage.delete(path)
                raise
    except ValidationError as exc:
        return JsonResponse({'error': ' '.join(exc.messages)}, status=400)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=401)

    synchronize(only_ids=[operation.pk])
    operation.refresh_from_db()
    if operation.state == 'done':
        mark_local_notice_awaiting_review(notification_id)
        return _action_json_response(request, message_text='Mantención enviada a revisión.', status=200)
    if operation.state == 'conflict':
        error_message = operation.error or 'No se pudo enviar el informe de mantención.'
        for path in operation.payload.get('images', []):
            default_storage.delete(path)
        operation.delete()
        return JsonResponse({'error': error_message}, status=409)
    schedule()
    return _action_json_response(
        request,
        message_text='Informe guardado en este dispositivo. Se enviará cuando haya conexión.',
        status=202,
    )


@require_POST
def dismiss(request, identifier):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Inicia sesión.'}, status=401)
    try:
        identity = engine.online_session()['user']
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=401)
    target_id = str(identifier)
    cached = read_local_inbox()
    for item in cached.get('items', []):
        if str(item.get('pk')) == target_id:
            if item.get('kind') == 'defect' and not item.get('button_deleted'):
                dismissible = bool(item.get('dismissible', not item.get('can_confirm_defect')))
            else:
                dismissible = bool(item.get('dismissible', item.get('can_dismiss', True)))
            if not dismissible:
                return JsonResponse({'error': 'Esta notificación no se puede quitar.'}, status=404)
    remove_local_notice(identifier)
    entity = 'dismiss:' + target_id
    with transaction.atomic():
        if not PendingOperation.objects.filter(kind='inbox_dismiss', entity=entity, state__in=['pending', 'uploading']).exists():
            PendingOperation.objects.create(entity=entity, kind='inbox_dismiss', payload={
                'notice_id': int(identifier),
                'company_id': identity['company_id'],
                'principal_id': identity['principal_id'],
            })
        from .publication import schedule
        transaction.on_commit(schedule)
    return JsonResponse({'dismissed': True, 'id': int(identifier), 'url': reverse('notifications')})


@require_POST
def confirm_defect(request, notification_id):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Inicia sesión.'}, status=401)
    if not is_administrator(request.user):
        return JsonResponse({'error': 'Solo los administradores pueden confirmar desperfectos.'}, status=403)
    try:
        cloud.request(f'/inbox/confirm-defect/{notification_id}', {})
    except cloud.CloudError as exc:
        return JsonResponse({'error': str(exc)}, status=exc.status)
    cached = read_local_inbox()
    target = next((item for item in cached.get('items', []) if str(item.get('pk')) == str(notification_id)), None)
    if target and target.get('maintenance_key') and target.get('title'):
        for item in list(cached.get('items', [])):
            if (item.get('kind') == 'defect' and not item.get('button_deleted')
                    and item.get('maintenance_key') == target.get('maintenance_key')
                    and item.get('title') == target.get('title')):
                remove_local_notice(item.get('pk'))
    else:
        remove_local_notice(notification_id)
    return _action_json_response(request, message_text='Desperfecto confirmado.', status=200)


@require_POST
def action(request, action, identifier):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Inicia sesión.'}, status=401)
    if action == 'dismiss':
        return dismiss(request, identifier)
    try:
        cloud.request(f'/inbox/{action}/{identifier}', {
            'decision': request.POST.get('decision'), 'message': request.POST.get('message'),
        })
    except cloud.CloudError as exc:
        return JsonResponse({'error': str(exc)}, status=exc.status)
    if action == 'decide':
        remove_local_review(identifier)
    return _action_json_response(request, message_text='La acción se confirmó en la nube.', status=200)


@require_GET
def evidence(request, report_id, image_number):
    if not request.user.is_authenticated:
        return HttpResponse(status=401)
    from tempfile import TemporaryFile
    from .cloud import binary_response
    try:
        photo = binary_response(f'/inbox/evidence/{report_id}/{image_number}')
    except cloud.CloudError as exc:
        return HttpResponse(str(exc), status=exc.status)
    stream = TemporaryFile()
    stream.write(photo)
    stream.seek(0)
    response = FileResponse(stream, content_type='image/jpeg')
    response['Cache-Control'] = 'private, no-store'
    return response


def send_report(operation, work, client):
    from .spare_parts import invalidate_cache

    payload = operation.payload
    receipt = client.request('/inbox/submit/' + str(payload['notice_id']), {
        'operation_id': str(operation.pk), 'title': payload['title'], 'description': payload['description'],
        'photo_count': len(payload['images']),
        'used_parts': payload.get('used_parts') or [],
    })
    if receipt.get('committed'):
        invalidate_cache(work.get('directory') or work['media'].parent)
        return
    root = work['media'].resolve()
    for index, reference in enumerate(payload['images'], start=1):
        path = (root / reference).resolve()
        if not path.is_relative_to(root / 'reports') or not path.is_file():
            raise cloud.CloudError('No está disponible una foto del informe local.', 409)
        client.request(f'/inbox/upload/{operation.pk}/{index}', method='PUT', body_file=path, content_type='image/jpeg')
    client.request('/inbox/confirm/' + str(operation.pk), {})
    invalidate_cache(work.get('directory') or work['media'].parent)


def detach_local_repair(repair_id, *, resolved):
    target_id = str(repair_id)
    with transaction.atomic():
        for model in (Motor, PdfMarker):
            for button in model.objects.all().only('pk', 'maintenance_defects'):
                if not button.maintenance_defects:
                    continue
                rows = []
                for row in button.maintenance_defects:
                    if row.get('repair_id') != target_id:
                        rows.append(row)
                    elif not resolved:
                        rows.append({key: value for key, value in row.items() if key != 'repair_id'})
                if rows != button.maintenance_defects:
                    button.maintenance_defects = rows
                    button.save(update_fields=['maintenance_defects'])
        if resolved:
            ResolvedDefect.objects.get_or_create(pk=repair_id)
            DefectRepair.objects.filter(pk=repair_id).update(status=DefectRepair.Status.DONE)
        else:
            DefectRepair.objects.filter(pk=repair_id).exclude(status=DefectRepair.Status.DONE).delete()


@require_POST
def submit_repair(request, repair_id):
    from mobileApp.repair_views import text_field
    from mobileApp.spare_parts import parse_parts_payload
    from .publication import schedule, synchronize

    if not request.user.is_authenticated or not request.user.is_active:
        return JsonResponse({'error': 'Inicia sesión.'}, status=401)
    try:
        attempt_raw = request.POST.get('attempt', '')
        if not re.fullmatch(r'\d+', str(attempt_raw)):
            raise ValidationError('Esta solicitud cambió. Revisa la versión actual en tu buzón.')
        attempt = int(attempt_raw)
        title = text_field(request.POST, 'title', 120)
        description = text_field(request.POST, 'description', 2000)
        today = timezone.localdate()
        try:
            performed_on = date.fromisoformat(request.POST.get('performed_on') or today.isoformat())
        except ValueError:
            raise ValidationError('Indica una fecha válida para el arreglo.')
        if performed_on > today:
            raise ValidationError('La fecha del arreglo no puede ser futura.')
        repair_files = _non_empty_uploads(request.FILES.getlist('images'))
        if len(repair_files) > 1:
            raise ValidationError('Adjunta hasta una imagen del arreglo.')
        raw_photos = [(False, photo) for photo in prepared_images(repair_files)]
        full = bool(request.POST.get('full_maintenance'))
        maintenance_title = ''
        maintenance_description = ''
        if full:
            maintenance_title = text_field(request.POST, 'maintenance_title', 120)
            maintenance_description = text_field(request.POST, 'maintenance_description', 2000)
            raw_photos.extend((True, photo) for photo in prepared_images(_non_empty_uploads(request.FILES.getlist('maintenance_images'))))
        used_parts = parse_parts_payload(request.POST.get('used_parts'))
        identity = engine.online_session()['user']
        entity = 'repair:' + str(repair_id)
        with transaction.atomic():
            if PendingOperation.objects.filter(kind='repair', entity=entity, state__in=['pending', 'uploading']).exists():
                raise ValidationError('Este informe de arreglo ya está pendiente de envío.')
            saved_photos = []
            try:
                for is_maintenance, photo in raw_photos:
                    path = default_storage.save(f'reports/{uuid4().hex}.jpg', ContentFile(photo))
                    saved_photos.append({'path': path, 'maintenance': is_maintenance})
                operation = PendingOperation.objects.create(entity=entity, kind='repair', payload={
                    'repair_id': str(repair_id), 'attempt': attempt,
                    'title': title, 'description': description, 'performed_on': performed_on.isoformat(),
                    'full_maintenance': full,
                    'maintenance_title': maintenance_title, 'maintenance_description': maintenance_description,
                    'photos': saved_photos,
                    'used_parts': [{'spare_part_id': pid, 'quantity': qty} for pid, qty in used_parts],
                    'company_id': identity['company_id'], 'principal_id': identity['principal_id'],
                })
            except Exception:
                for item in saved_photos:
                    default_storage.delete(item['path'])
                raise
    except ValidationError as exc:
        return JsonResponse({'error': ' '.join(exc.messages)}, status=400)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=401)

    synchronize(only_ids=[operation.pk])
    operation.refresh_from_db()
    if operation.state == 'done':
        DefectRepair.objects.filter(pk=repair_id).update(status=DefectRepair.Status.REVIEW, attempt=attempt + 1)
        mark_local_repair_status(repair_id, 'review', message='Arreglo enviado a revisión.')
        return _action_json_response(request, message_text='Arreglo enviado a revisión.', status=200)
    if operation.state == 'conflict':
        error_message = operation.error or 'No se pudo enviar el informe de arreglo.'
        for item in operation.payload.get('photos', []):
            default_storage.delete(item['path'])
        operation.delete()
        return JsonResponse({'error': error_message}, status=409)
    schedule()
    return _action_json_response(
        request,
        message_text='Informe de arreglo guardado en este dispositivo. Se enviará cuando haya conexión.',
        status=202,
    )


def send_repair_report(operation, work, client):
    from .spare_parts import invalidate_cache

    payload = operation.payload
    receipt = client.request('/inbox/repairs/submit/' + str(payload['repair_id']), {
        'operation_id': str(operation.pk),
        'attempt': payload['attempt'],
        'title': payload['title'],
        'description': payload['description'],
        'performed_on': payload['performed_on'],
        'full_maintenance': payload['full_maintenance'],
        'maintenance_title': payload.get('maintenance_title', ''),
        'maintenance_description': payload.get('maintenance_description', ''),
        'photos': [{'maintenance': bool(p['maintenance'])} for p in payload['photos']],
        'used_parts': payload.get('used_parts') or [],
    })
    if receipt.get('committed'):
        invalidate_cache(work.get('directory') or work['media'].parent)
        return
    root = work['media'].resolve()
    for index, photo in enumerate(payload['photos'], start=1):
        path = (root / photo['path']).resolve()
        if not path.is_relative_to(root / 'reports') or not path.is_file():
            raise cloud.CloudError('No está disponible una foto del arreglo local.', 409)
        client.request(f'/inbox/repairs/upload/{operation.pk}/{index}', method='PUT', body_file=path, content_type='image/jpeg')
    client.request('/inbox/repairs/confirm/' + str(operation.pk), {})
    invalidate_cache(work.get('directory') or work['media'].parent)


@require_POST
def review_repair(request, repair_id):
    if not is_administrator(request.user):
        return JsonResponse({'error': 'Solo los administradores pueden revisar arreglos.'}, status=403)
    try:
        cloud.request(f'/inbox/repairs/review/{repair_id}', {
            'attempt': request.POST.get('attempt'),
            'repair_decision': request.POST.get('repair_decision'),
            'repair_feedback': request.POST.get('repair_feedback', ''),
            'maintenance_decision': request.POST.get('maintenance_decision'),
            'maintenance_feedback': request.POST.get('maintenance_feedback', ''),
        })
    except cloud.CloudError as exc:
        return JsonResponse({'error': str(exc)}, status=exc.status)
    if request.POST.get('repair_decision') == 'accept':
        detach_local_repair(repair_id, resolved=True)
        remove_local_repair(repair_id)
    else:
        feedback = request.POST.get('repair_feedback', '')
        DefectRepair.objects.filter(pk=repair_id).update(
            status=DefectRepair.Status.OPEN,
            repair_feedback=feedback,
        )
        remove_local_inspect(repair_id)
        mark_local_repair_status(repair_id, 'open', feedback=feedback)
    return _action_json_response(request, message_text='Revisión de arreglo confirmada.', status=200)


@require_POST
def decline_repair(request, repair_id):
    if not is_administrator(request.user):
        return JsonResponse({'error': 'Solo los administradores pueden declinar arreglos.'}, status=403)
    try:
        cloud.request(f'/inbox/repairs/decline/{repair_id}', {})
    except cloud.CloudError as exc:
        return JsonResponse({'error': str(exc)}, status=exc.status)
    detach_local_repair(repair_id, resolved=False)
    remove_local_repair(repair_id)
    return _action_json_response(request, message_text='Solicitud de arreglo eliminada.', status=200)


@require_GET
def repair_image(request, photo_id):
    if not request.user.is_authenticated:
        return HttpResponse(status=401)
    from tempfile import TemporaryFile
    from .cloud import binary_response
    try:
        photo = binary_response(f'/inbox/repairs/evidence/{photo_id}')
    except cloud.CloudError as exc:
        return HttpResponse(str(exc), status=exc.status)
    stream = TemporaryFile()
    stream.write(photo)
    stream.seek(0)
    response = FileResponse(stream, content_type='image/jpeg')
    response['Cache-Control'] = 'private, no-store'
    return response


def history_cache_path():
    return engine.active_directory / 'repair-history.json'


@require_GET
def repair_history(request):
    if not request.user.is_authenticated:
        return redirect('index')
    path = history_cache_path()
    try:
        data = cloud.request('/repairs/history', timeout=8)
        temporary = path.with_name('repair-history-' + uuid4().hex + '.tmp')
        try:
            temporary.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    except cloud.CloudError as exc:
        messages.warning(request, str(exc))
        try:
            data = json.loads(path.read_text(encoding='utf-8')) if exc.status not in (401, 403) else {'items': []}
        except (OSError, ValueError):
            data = {'items': []}
    items = []
    for item in data.get('items', []):
        entry = dict(item)
        if entry.get('performed_on'):
            entry['performed_on'] = date.fromisoformat(entry['performed_on'])
        entry['applied_parts'] = entry.get('used_parts') or []
        items.append(entry)
    return html_response(render(request, 'mobileApp/repair_history.html', {
        'page': Paginator(items, 30).get_page(request.GET.get('page')),
        'admin': is_administrator(request.user),
        'asset_version': asset_version(),
        **brand_context(),
    }))


@require_POST
def delete_repair_history(request, repair_id):
    if not is_administrator(request.user):
        return JsonResponse({'error': 'Solo los administradores pueden eliminar del historial.'}, status=403)
    if request.POST.get('confirm') != 'yes':
        return JsonResponse({'error': 'Confirma la eliminación permanente.'}, status=400)
    try:
        cloud.request(f'/repairs/history/{repair_id}/delete', {'confirm': 'yes'})
    except cloud.CloudError as exc:
        return JsonResponse({'error': str(exc)}, status=exc.status)
    DefectRepair.objects.filter(pk=repair_id, status=DefectRepair.Status.DONE).delete()
    messages.success(request, 'Registro eliminado del historial.')
    return JsonResponse({'url': reverse('repair_history')})
