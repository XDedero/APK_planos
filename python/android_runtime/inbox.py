"""Render the shared inbox locally and persist unsent reports per account."""
from datetime import date, datetime
from html import unescape
import json
import re
from uuid import uuid4

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.paginator import Paginator
from django.db import transaction
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.template.loader import get_template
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


def prepare_item(item, user_pk=None):
    for field in ('day', 'last_maintenance', 'due_date'):
        if item.get(field):
            item[field] = date.fromisoformat(item[field])
    if item.get('latest'):
        item['latest']['performed_on'] = date.fromisoformat(item['latest']['performed_on'])
    if item.get('repair'):
        repair = item['repair']
        if repair.get('performed_on'):
            repair['performed_on'] = date.fromisoformat(repair['performed_on'])
        repair.setdefault('pk', repair['id'])
        repair['assigned_by_id'] = user_pk if repair.get('assigned_by_me') else None
    try:
        item['get_kind_display'] = MaintenanceNotification.Kind(item['kind']).label
    except ValueError:
        item['get_kind_display'] = 'Notificación'


def delivery_events(data):
    template = get_template('mobileApp/maintenance_notice_text.html')
    items = {str(item['pk']): item for item in data['items']}
    # The snapshot appends each review and its corresponding event in the same order.
    reviews = iter(data['reviews'])
    for event in data['events']:
        if event['kind'] == 'review':
            report = next(reviews)
            report['created_at'] = datetime.fromisoformat(report['created_at'])
            context = {'report': report}
        else:
            item = items[event['id'].split(':', 1)[0]]
            prepare_item(item)
            context = {'item': item}
        title = unescape(template.render({**context, 'heading': True}).strip())
        paragraphs = template.render({**context, 'notification': True}).split('</p>')
        body = '\n'.join(text for part in paragraphs if (text := unescape(strip_tags(part)).strip()))
        yield {'id': event['id'], 'kind': event['kind'], 'title': title, 'body': body}


def cache_path():
    return engine.active_directory / 'inbox.json'


def refresh():
    import json

    path = cache_path()
    try:
        cached = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        cached = {}
    if cached and not cloud.request('/inbox/changes?revision=' + cached['revision'], timeout=5)['changed']:
        return cached
    data = cloud.request('/inbox', timeout=8)
    temporary = path.with_name('inbox-' + uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return data


def download_inbox():
    import json

    try:
        return refresh(), ''
    except cloud.CloudError as exc:
        if exc.status in (401, 403):
            return {}, str(exc)
        try:
            return json.loads(cache_path().read_text(encoding='utf-8')), str(exc)
        except (OSError, ValueError):
            return {}, str(exc)


@require_GET
def notifications(request):
    if not request.user.is_authenticated:
        return redirect('index')
    data, error = download_inbox()
    if error:
        messages.warning(request, error)
    queued = {row.entity for row in PendingOperation.objects.filter(kind='maintenance', state__in=['pending', 'uploading'])}
    queued_repairs = {row.entity for row in PendingOperation.objects.filter(kind='repair', state__in=['pending', 'uploading'])}
    for item in data.get('items', []):
        prepare_item(item, request.user.pk)
        if 'notice:' + str(item['pk']) in queued:
            item['awaiting_review'] = True
        if item.get('repair') and 'repair:' + str(item['repair']['id']) in queued_repairs:
            item['repair']['status'] = 'review'
            item['message'] = 'Arreglo guardado en este dispositivo. Se enviará cuando haya conexión.'
    for report in data.get('reviews', []):
        report['created_at'] = datetime.fromisoformat(report['created_at'])
    return html_response(render(request, 'mobileApp/maintenance_inbox.html', {
        'page': Paginator(data.get('items', []), 25).get_page(request.GET.get('page')),
        'review_page': Paginator(data.get('reviews', []), 25).get_page(request.GET.get('revision')),
        'can_reply': request.user.is_staff, 'inbox_revision': data.get('revision', ''),
        'asset_version': asset_version(), **brand_context(),
    }))


@require_GET
def changes(request):
    if not request.user.is_authenticated:
        return HttpResponse(status=401)
    if request.GET.get('revision') is None:
        return JsonResponse({'changed': True})
    from urllib.parse import urlencode
    try:
        return JsonResponse(cloud.request('/inbox/changes?' + urlencode({'revision': request.GET['revision']}), timeout=5))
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

    if not can_report(request.user):
        return JsonResponse({'error': 'No puedes enviar esta mantención.'}, status=403)
    title = request.POST.get('title', '').strip()
    description = request.POST.get('description', '').strip()
    try:
        if not 1 <= len(title) <= 120 or len(description) > 2000:
            raise ValidationError('Ingresa un título de hasta 120 caracteres y una descripción de hasta 2.000.')
        photos = prepared_images(request.FILES.getlist('images'))
        identity = engine.online_session()['user']
        entity = 'notice:' + str(notification_id)
        with transaction.atomic():
            if PendingOperation.objects.filter(kind='maintenance', entity=entity, state__in=['pending', 'uploading']).exists():
                raise ValidationError('Este informe ya está pendiente de envío.')
            paths = []
            try:
                for photo in photos:
                    paths.append(default_storage.save(f'reports/{uuid4().hex}.jpg', ContentFile(photo)))
                PendingOperation.objects.create(entity=entity, kind='maintenance', payload={
                    'notice_id': notification_id, 'title': title, 'description': description, 'images': paths,
                    'company_id': identity['company_id'], 'principal_id': identity['principal_id'],
                })
            except Exception:
                for path in paths:
                    default_storage.delete(path)
                raise
            from .publication import schedule
            transaction.on_commit(schedule)
    except ValidationError as exc:
        return JsonResponse({'error': ' '.join(exc.messages)}, status=400)
    messages.success(request, 'Informe guardado en este dispositivo. Se enviará cuando haya conexión.')
    return JsonResponse({'url': reverse('notifications')}, status=202)


@require_POST
def action(request, action, identifier):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Inicia sesión.'}, status=401)
    try:
        cloud.request(f'/inbox/{action}/{identifier}', {
            'decision': request.POST.get('decision'), 'message': request.POST.get('message'),
        })
    except cloud.CloudError as exc:
        return JsonResponse({'error': str(exc)}, status=exc.status)
    messages.success(request, 'La acción se confirmó en la nube.')
    return JsonResponse({'url': reverse('notifications')})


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
    payload = operation.payload
    receipt = client.request('/inbox/submit/' + str(payload['notice_id']), {
        'operation_id': str(operation.pk), 'title': payload['title'], 'description': payload['description'],
        'photo_count': len(payload['images']),
    })
    if receipt.get('committed'):
        return
    root = work['media'].resolve()
    for index, reference in enumerate(payload['images'], start=1):
        path = (root / reference).resolve()
        if not path.is_relative_to(root / 'reports') or not path.is_file():
            raise cloud.CloudError('No está disponible una foto del informe local.', 409)
        client.request(f'/inbox/upload/{operation.pk}/{index}', method='PUT', body_file=path, content_type='image/jpeg')
    client.request('/inbox/confirm/' + str(operation.pk), {})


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
        repair_files = request.FILES.getlist('images')
        if len(repair_files) > 1:
            raise ValidationError('Adjunta hasta una imagen del arreglo.')
        raw_photos = [(False, photo) for photo in prepared_images(repair_files)]
        full = bool(request.POST.get('full_maintenance'))
        maintenance_title = ''
        maintenance_description = ''
        if full:
            maintenance_title = text_field(request.POST, 'maintenance_title', 120)
            maintenance_description = text_field(request.POST, 'maintenance_description', 2000)
            raw_photos.extend((True, photo) for photo in prepared_images(request.FILES.getlist('maintenance_images')))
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
        messages.success(request, 'Arreglo enviado a revisión.')
        return JsonResponse({'url': reverse('notifications')})
    if operation.state == 'conflict':
        error_message = operation.error or 'No se pudo enviar el informe de arreglo.'
        for item in operation.payload.get('photos', []):
            default_storage.delete(item['path'])
        operation.delete()
        return JsonResponse({'error': error_message}, status=409)
    schedule()
    messages.success(request, 'Informe de arreglo guardado en este dispositivo. Se enviará cuando haya conexión.')
    return JsonResponse({'url': reverse('notifications')}, status=202)


def send_repair_report(operation, work, client):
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
    })
    if receipt.get('committed'):
        return
    root = work['media'].resolve()
    for index, photo in enumerate(payload['photos'], start=1):
        path = (root / photo['path']).resolve()
        if not path.is_relative_to(root / 'reports') or not path.is_file():
            raise cloud.CloudError('No está disponible una foto del arreglo local.', 409)
        client.request(f'/inbox/repairs/upload/{operation.pk}/{index}', method='PUT', body_file=path, content_type='image/jpeg')
    client.request('/inbox/repairs/confirm/' + str(operation.pk), {})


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
    else:
        DefectRepair.objects.filter(pk=repair_id).update(
            status=DefectRepair.Status.OPEN,
            repair_feedback=request.POST.get('repair_feedback', ''),
        )
    messages.success(request, 'Revisión de arreglo confirmada.')
    return JsonResponse({'url': reverse('notifications')})


@require_POST
def decline_repair(request, repair_id):
    if not is_administrator(request.user):
        return JsonResponse({'error': 'Solo los administradores pueden declinar arreglos.'}, status=403)
    try:
        cloud.request(f'/inbox/repairs/decline/{repair_id}', {})
    except cloud.CloudError as exc:
        return JsonResponse({'error': str(exc)}, status=exc.status)
    detach_local_repair(repair_id, resolved=False)
    messages.success(request, 'Solicitud de arreglo eliminada.')
    return JsonResponse({'url': reverse('notifications')})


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
