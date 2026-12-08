from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.views.decorators.http import require_http_methods, require_POST

from .authorization import api_permissions, can_manage_plan_permissions
from .models import PlanEditGrant
from .pdf_views import error_response, json_body, pdf_data
from .project_views import get_plan


@require_POST
@api_permissions(allow_add=True)
def edit_plan_draft(request, kind, plan_id):
    from .plan_drafts import working_copy
    from .views import plan_data
    original = get_plan(kind, plan_id)
    if json_body(request).get('discard') is True:
        parent = original.draft_of if original.draft_of_id else original
        parent.drafts.filter(draft_user=request.user).delete()
        original = parent
    try:
        plan = working_copy(original, request.user)
    except PermissionError as exc:
        return error_response(exc, 403)
    return JsonResponse({'plan': pdf_data(plan) if kind == 'pdf' else plan_data(plan, detail=True)})


@require_http_methods(['GET', 'POST'])
@api_permissions()
def plan_edit_permissions(request, kind, plan_id):
    from .plan_drafts import PERMISSION_CHANGED

    plan = get_plan(kind, plan_id)
    if plan.draft_of_id:
        plan = plan.draft_of
    if not can_manage_plan_permissions(request.user, plan):
        return error_response('Solo el dueño del plano o el administrador principal puede gestionar estos permisos.', 403)
    users = get_user_model().objects.filter(is_active=True).filter(
        Q(app_profile__role__in=['worker', 'administrator']) | Q(is_superuser=True, app_profile__isnull=True)
    ).exclude(pk=request.user.pk).order_by('first_name', 'last_name', 'username').distinct()
    if request.method == 'POST':
        try:
            data = json_body(request)
            requested = requested_grants(data)
            if set(users.filter(pk__in=requested).values_list('pk', flat=True)) != requested.keys():
                raise ValidationError('Solo puede autorizar trabajadores o administradores activos.')
            with transaction.atomic():
                type(plan).objects.select_for_update().get(pk=plan.pk)
                grants = PlanEditGrant.objects.filter(cloud_key=plan.cloud_key)
                previous = dict(grants.values_list('user_id', 'level'))
                if 'grants' not in data:
                    requested = {pk: previous.get(pk, level) for pk, level in requested.items()}
                reduced = [pk for pk, level in previous.items()
                           if pk not in requested or (level == PlanEditGrant.Level.FULL and requested[pk] != level)]
                plan.drafts.filter(draft_user_id__in=reduced).update(draft_version=PERMISSION_CHANGED)
                grants.exclude(user_id__in=requested).delete()
                for user_id, level in requested.items():
                    if previous.get(user_id) != level:
                        grants.update_or_create(user_id=user_id, cloud_key=plan.cloud_key, defaults={'level': level})
        except ValidationError as exc:
            return error_response(exc)
    selected = dict(PlanEditGrant.objects.filter(cloud_key=plan.cloud_key).values_list('user_id', 'level'))
    return JsonResponse({'users': [
        {'id': user.pk, 'name': user.get_full_name().strip() or user.get_username(), 'username': user.get_username(),
         'can_edit': user.pk in selected, 'level': selected.get(user.pk, '')} for user in users]})


def requested_grants(data):
    if 'grants' in data:
        entries = data['grants']
    else:
        ids = data.get('user_ids')
        entries = [{'user_id': pk, 'level': PlanEditGrant.Level.ADD} for pk in ids] if isinstance(ids, list) else None
    if not isinstance(entries, list) or len(entries) > 1000:
        raise ValidationError('Seleccione una lista válida de usuarios.')
    grants = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValidationError('Seleccione un usuario y un nivel de permiso válidos.')
        pk, level = entry.get('user_id'), entry.get('level')
        if type(pk) is not int or not 0 < pk < 2**63 or pk in grants or level not in PlanEditGrant.Level.values:
            raise ValidationError('Seleccione un usuario y un nivel de permiso válidos.')
        grants[pk] = level
    return grants
