from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_http_methods, require_POST

from .authorization import (
    api_permissions,
    can_manage_all_plan_permissions,
    can_manage_plan_permissions,
    is_administrator,
    manageable_sectors_for_user,
    plan_owner_username,
)
from .models import PlanEditGrant
from .pdf_views import error_response, json_body, pdf_data
from .project_views import get_plan


def permission_user_name(user):
    full_name = user.get_full_name().strip()
    if full_name:
        return full_name
    profile = getattr(user, 'app_profile', None)
    if profile and profile.rut:
        return profile.rut
    username = user.get_username()
    if username == 'company_owner' or username.startswith('company_member_'):
        return 'Usuario'
    return username


@require_POST
@api_permissions(allow_add=True)
def edit_plan_draft(request, kind, plan_id):
    from .views import plan_data
    original = get_plan(kind, plan_id)
    parent = original.draft_of if original.draft_of_id else original
    if not parent.auto_save:
        parent.auto_save = True
        parent.save(update_fields=['auto_save'])
    return JsonResponse({'plan': pdf_data(parent) if kind == 'pdf' else plan_data(parent, detail=True)})


@require_http_methods(['GET', 'POST'])
@api_permissions(allow_add=True)
def plan_edit_permissions(request, kind, plan_id):
    from .plan_drafts import PERMISSION_CHANGED

    request_plan = get_plan(kind, plan_id)
    plan = request_plan.draft_of if request_plan.draft_of_id else request_plan
    if not can_manage_plan_permissions(request.user, request_plan):
        return error_response('Solo el dueño del plano, el administrador principal o el creador de un sector puede gestionar estos permisos.', 403)
    if request.method == 'GET':
        from . import shared_accounts
        shared_accounts.sync_accounts_best_effort()
    full_manager = can_manage_all_plan_permissions(request.user, plan)
    draft = request_plan if request_plan.draft_of_id and request_plan.draft_user_id == request.user.pk else (
        plan.drafts.filter(draft_user=request.user).order_by('-id').first()
    )
    available_sectors = {}
    for row in manageable_sectors_for_user(request.user, request_plan):
        available_sectors[row['id']] = row
    if draft:
        for row in (draft.sectors or []):
            if isinstance(row, dict) and isinstance(row.get('id'), str):
                if full_manager or row.get('created_by') == request.user.get_username():
                    available_sectors.setdefault(row['id'], row)
    allowed_levels = (
        {PlanEditGrant.Level.ADD, PlanEditGrant.Level.SECTOR, PlanEditGrant.Level.FULL}
        if full_manager else {PlanEditGrant.Level.SECTOR}
    )
    users = get_user_model().objects.filter(is_active=True).filter(
        Q(app_profile__role__in=['worker', 'administrator']) | Q(is_superuser=True, app_profile__isnull=True)
    ).select_related('app_profile').exclude(pk=request.user.pk).exclude(username=plan_owner_username(plan)).exclude(
        app_profile__is_primary_administrator=True,
    )
    if not full_manager:
        if not is_administrator(request.user):
            users = users.exclude(Q(app_profile__role='administrator') | Q(is_superuser=True))
        protected_users = PlanEditGrant.objects.filter(cloud_key=plan.cloud_key).exclude(
            level=PlanEditGrant.Level.SECTOR, sector_id__in=available_sectors.keys(),
        ).values_list('user_id', flat=True)
        users = users.exclude(pk__in=protected_users)
    users = users.order_by('first_name', 'last_name', 'username').distinct()
    if request.method == 'POST':
        try:
            data = json_body(request)
            requested, preserved_orphans = requested_grants(data, available_sectors, allowed_levels=allowed_levels)
            if requested and get_user_model().objects.filter(pk__in=requested, app_profile__role='viewer').exists():
                raise ValidationError('No se pueden otorgar permisos a usuarios visualizadores.')
            if set(users.filter(pk__in=requested).values_list('pk', flat=True)) != requested.keys():
                raise ValidationError('Solo puede autorizar trabajadores o administradores activos.')
            rank = {'': 0, PlanEditGrant.Level.SECTOR: 1, PlanEditGrant.Level.ADD: 2, PlanEditGrant.Level.FULL: 3}
            with transaction.atomic():
                get_object_or_404(type(plan).objects.select_for_update(), pk=plan.pk)
                grants = PlanEditGrant.objects.filter(cloud_key=plan.cloud_key)
                if full_manager:
                    previous = {user_id: (level, sector_id) for user_id, level, sector_id in grants.values_list('user_id', 'level', 'sector_id')}
                    for pk in preserved_orphans:
                        if pk in previous and previous[pk][0] == PlanEditGrant.Level.SECTOR:
                            requested[pk] = previous[pk]
                    if 'grants' not in data:
                        requested = {pk: previous.get(pk, val) for pk, val in requested.items()}
                    reduced = [
                        pk for pk, (old_level, old_sector) in previous.items()
                        if pk not in requested
                        or rank.get(requested[pk][0], 0) < rank.get(old_level, 0)
                        or (old_level == PlanEditGrant.Level.SECTOR and requested[pk][0] == PlanEditGrant.Level.SECTOR
                            and requested[pk][1] != old_sector)
                    ]
                    reduced.extend(pk for pk, (level, _) in requested.items()
                                   if level == PlanEditGrant.Level.SECTOR and pk not in previous)
                    plan.drafts.filter(draft_user_id__in=reduced).update(draft_version=PERMISSION_CHANGED)
                    grants.exclude(user_id__in=requested).delete()
                    for user_id, (level, sector_id) in requested.items():
                        if previous.get(user_id) != (level, sector_id):
                            grants.update_or_create(
                                user_id=user_id, cloud_key=plan.cloud_key,
                                defaults={'level': level, 'sector_id': sector_id},
                            )
                else:
                    if 'grants' not in data:
                        raise ValidationError('Indica los permisos por sector usando la lista de concesiones.')
                    blocked = grants.filter(user_id__in=requested).exclude(
                        level=PlanEditGrant.Level.SECTOR, sector_id__in=available_sectors.keys(),
                    ).exists()
                    if blocked:
                        raise ValidationError('No puedes modificar permisos asignados fuera de tus sectores.')
                    scoped = grants.filter(level=PlanEditGrant.Level.SECTOR, sector_id__in=available_sectors.keys())
                    previous = {user_id: (level, sector_id) for user_id, level, sector_id in scoped.values_list('user_id', 'level', 'sector_id')}
                    affected = {
                        pk for pk, (_, old_sector) in previous.items()
                        if pk not in requested or requested[pk][1] != old_sector
                    } | {
                        pk for pk, (_, new_sector) in requested.items()
                        if previous.get(pk, ('', ''))[1] != new_sector
                    }
                    if affected:
                        plan.drafts.filter(draft_user_id__in=affected).update(draft_version=PERMISSION_CHANGED)
                    scoped.exclude(user_id__in=requested).delete()
                    for user_id, (level, sector_id) in requested.items():
                        if previous.get(user_id) != (level, sector_id):
                            grants.update_or_create(
                                user_id=user_id, cloud_key=plan.cloud_key,
                                defaults={'level': level, 'sector_id': sector_id},
                            )
        except ValidationError as exc:
            return error_response(exc)
    selected = {user_id: (level, sector_id)
                for user_id, level, sector_id in PlanEditGrant.objects.filter(cloud_key=plan.cloud_key).values_list('user_id', 'level', 'sector_id')}
    return JsonResponse({
        'permission_scope': 'full' if full_manager else 'sector_creator',
        'allowed_levels': (
            [PlanEditGrant.Level.ADD, PlanEditGrant.Level.SECTOR, PlanEditGrant.Level.FULL]
            if full_manager else [PlanEditGrant.Level.SECTOR]
        ),
        'sectors': [{'id': row['id'], 'name': row['name'], 'page': row.get('page', 1), 'created_by': row.get('created_by', '')}
                    for row in available_sectors.values()],
        'users': [
            {'id': user.pk, 'name': permission_user_name(user),
             'can_edit': user.pk in selected, 'level': selected.get(user.pk, ('', ''))[0],
             'sector_id': selected.get(user.pk, ('', ''))[1]} for user in users],
    })


def requested_grants(data, available_sectors, *, allowed_levels=None):
    if 'grants' in data:
        entries = data['grants']
    else:
        ids = data.get('user_ids')
        entries = [{'user_id': pk, 'level': PlanEditGrant.Level.ADD} for pk in ids] if isinstance(ids, list) else None
    if not isinstance(entries, list) or len(entries) > 1000:
        raise ValidationError('Seleccione una lista válida de usuarios.')
    grants = {}
    preserved_orphans = set()
    valid_levels = set(PlanEditGrant.Level.values) if allowed_levels is None else set(allowed_levels)
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValidationError('Seleccione un usuario y un nivel de permiso válidos.')
        pk, level = entry.get('user_id'), entry.get('level')
        if type(pk) is not int or not 0 < pk < 2**63 or pk in grants or pk in preserved_orphans:
            raise ValidationError('Seleccione un usuario y un nivel de permiso válidos.')
        if level == '__deleted_sector__':
            preserved_orphans.add(pk)
            continue
        if level not in valid_levels:
            raise ValidationError('Seleccione un usuario y un nivel de permiso válidos.')
        sector_id = ''
        if level == PlanEditGrant.Level.SECTOR:
            if not available_sectors:
                raise ValidationError('El plano debe tener al menos un sector para asignar permisos por sector.')
            raw_sector = entry.get('sector_id')
            if not isinstance(raw_sector, str) or raw_sector not in available_sectors:
                raise ValidationError('Seleccione un sector válido del plano.')
            sector_id = raw_sector
        grants[pk] = (level, sector_id)
    return grants, preserved_orphans
