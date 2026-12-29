"""Object permissions shared by drawing endpoints and the interface."""
from functools import wraps
import json

from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache


def is_administrator(user):
    profile = getattr(user, 'app_profile', None) if user.is_authenticated else None
    if profile is not None and profile.role != 'administrator':
        return False
    return bool(user.is_authenticated and user.is_active and (
        user.is_superuser or (user.is_staff and user.has_perm('mobileApp.administer_application'))))


def application_profile(user):
    return getattr(user, 'app_profile', None) if user.is_authenticated else None


def owns_plan(user, plan):
    if getattr(plan, 'draft_of_id', None):
        return owns_plan(user, plan.draft_of)
    if getattr(plan, 'owner_username', ''):
        return plan.owner_username == user.get_username()
    if getattr(plan, 'cloud_origin', ''):
        return False
    return plan.imported_by_id == user.pk


def plan_owner_username(plan):
    if plan.draft_of_id:
        return plan_owner_username(plan.draft_of)
    if plan.owner_username:
        return plan.owner_username
    if not getattr(plan, 'cloud_origin', '') and plan.imported_by_id:
        return plan.imported_by.get_username()
    return ''


def user_can_delete_plans(user):
    from .accounts import is_primary_administrator
    if not user.is_authenticated or not user.is_active:
        return False
    if is_primary_administrator(user):
        return True
    profile = application_profile(user)
    return bool(profile and profile.can_delete_plans)


def can_delete_plan(user, plan):
    if not user_can_delete_plans(user):
        return False
    if getattr(plan, 'draft_of_id', None):
        return plan.draft_user_id == user.pk or can_delete_plan(user, plan.draft_of)
    return can_access_plan(user, plan)


def can_toggle_auto_save(user, plan):
    return False


def roles_for(user):
    from .models import PlanRole
    return PlanRole.objects.filter(Q(users=user) | Q(role_groups__users=user)).distinct()


def has_role_configuration(user):
    return user.plan_roles.exists() or user.plan_role_groups.exists()


def prefetch_plan_edit_keys(user):
    profile = application_profile(user)
    if is_administrator(user) or (profile is not None and profile.role == 'worker'):
        # This instance belongs to the current read request. Grant changes are
        # still checked on the next request and before every write.
        user._listed_plan_edit_grants = {
            key: (level, sector_id)
            for key, level, sector_id in user.plan_edit_grants.values_list('cloud_key', 'level', 'sector_id')
        }


def plan_edit_grant(user, plan):
    from .accounts import is_primary_administrator

    if not user.is_authenticated or not user.is_active:
        return None, ''
    if getattr(plan, 'draft_of_id', None):
        return plan_edit_grant(user, plan.draft_of) if plan.draft_user_id == user.pk else (None, '')
    admin = is_administrator(user)
    if is_primary_administrator(user):
        return 'full', ''
    profile = application_profile(user)
    if not admin and profile is not None and profile.role != 'worker':
        return None, ''
    if owns_plan(user, plan):
        return 'full', ''
    if profile is None and not admin:
        return None, ''
    grants = getattr(user, '_listed_plan_edit_grants', None)
    entry = (grants.get(plan.cloud_key) if grants is not None else
             user.plan_edit_grants.filter(cloud_key=plan.cloud_key).values_list('level', 'sector_id').first())
    level, sector_id = entry or (None, '')
    if level == 'sector':
        sector_ids = {row.get('id') for row in (getattr(plan, 'sectors', None) or []) if isinstance(row, dict)}
        if not sector_id or sector_id not in sector_ids:
            return None, ''
        return 'sector', sector_id
    if level == 'add':
        return 'add', ''
    if admin:
        return 'full', ''
    return level, ''


def plan_edit_level(user, plan):
    return plan_edit_grant(user, plan)[0]


def can_edit_plan(user, plan):
    return plan_edit_level(user, plan) in ('add', 'sector', 'full')


def can_edit_plan_fully(user, plan):
    return plan_edit_level(user, plan) == 'full'


def can_create_plan_sectors(user, plan):
    return plan_edit_level(user, plan) in ('add', 'full')


def can_manage_all_plan_permissions(user, plan):
    from .accounts import is_primary_administrator
    return bool((owns_plan(user, plan) or is_primary_administrator(user)) and can_edit_plan_fully(user, plan))


def manageable_sectors_for_user(user, plan):
    if not user.is_authenticated or not user.is_active:
        return []
    original = plan.draft_of if getattr(plan, 'draft_of_id', None) else plan
    sectors_by_id = {}
    for row in (getattr(original, 'sectors', None) or []):
        if isinstance(row, dict) and isinstance(row.get('id'), str):
            sectors_by_id[row['id']] = row
    if getattr(plan, 'draft_of_id', None) and getattr(plan, 'draft_user_id', None) == user.pk:
        for row in (getattr(plan, 'sectors', None) or []):
            if isinstance(row, dict) and isinstance(row.get('id'), str) and row['id'] not in sectors_by_id:
                sectors_by_id[row['id']] = row
    all_sectors = list(sectors_by_id.values())
    if can_manage_all_plan_permissions(user, original):
        return all_sectors
    profile = application_profile(user)
    admin = is_administrator(user)
    if not admin and (profile is None or profile.role != 'worker'):
        return []
    if not can_edit_plan(user, original):
        return []
    username = user.get_username()
    return [row for row in all_sectors if row.get('created_by') == username]


def can_manage_plan_permissions(user, plan):
    return can_manage_all_plan_permissions(user, plan) or bool(manageable_sectors_for_user(user, plan))


def can_edit_button(user, button):
    return can_edit_plan_fully(user, button.plan)


def can_access_plan(user, plan, action='can_view'):
    if not user.is_authenticated or not user.is_active:
        return False
    if getattr(plan, 'draft_of_id', None):
        return can_edit_plan(user, plan)
    profile = application_profile(user)
    if profile is not None:
        if action == 'can_export':
            return can_edit_plan(user, plan)
        if profile.role == 'viewer' and plan.imported_by_id != user.pk and not getattr(plan, 'cloud_origin', '') and not hasattr(plan, 'saved_project'):
            return False
        return True
    if can_edit_plan(user, plan):
        return True
    roles = roles_for(user)
    if not has_role_configuration(user):
        return True
    relation = 'pdf_plans' if plan._meta.model_name == 'pdfplan' else 'cad_plans'
    return roles.filter(**{action: True}).filter(Q(all_plans=True) | Q(**{relation: plan})).exists()


def visible_plans(user, queryset):
    queryset = queryset.filter(draft_of__isnull=True)
    profile = application_profile(user)
    if profile is not None:
        if profile.role == 'viewer':
            condition = Q(saved_project__isnull=False) | Q(imported_by=user)
            if queryset.model._meta.model_name == 'pdfplan':
                condition |= ~Q(cloud_origin='')
            return queryset.filter(condition)
        return queryset
    if is_administrator(user):
        return queryset
    roles = roles_for(user)
    if not has_role_configuration(user) or roles.filter(can_view=True, all_plans=True).exists():
        return queryset
    relation = 'pdf_plans' if queryset.model._meta.model_name == 'pdfplan' else 'cad_plans'
    ids = roles.filter(can_view=True).values_list(relation, flat=True)
    return queryset.filter(Q(pk__in=ids) | Q(imported_by=user, owner_username='') | Q(owner_username=user.get_username()))


def workbook_plans(document):
    from .models import Plan, PdfPlan
    condition = Q(workbook=document) | Q(listing=document)
    cad = Plan.objects.defer('svg').filter(condition | Q(motors__workbook=document) | Q(motors__source_workbook=document)).distinct()
    pdf = PdfPlan.objects.filter(condition | Q(markers__workbook=document) | Q(markers__source_workbook=document)).distinct()
    return [*cad, *pdf]


def can_edit_workbook(user, document, *, plans=None):
    if not user.is_authenticated or not user.is_active:
        return False
    profile = application_profile(user)
    admin = is_administrator(user)
    if not admin and profile is not None and profile.role != 'worker':
        return False
    if plans is None:
        plans = workbook_plans(document)
    return all(can_edit_plan_fully(user, plan) for plan in plans) if plans else admin or document.updated_by_id == user.pk


def can_export_workbook(user, plans):
    if not user.is_authenticated or not user.is_active:
        return False
    profile = application_profile(user)
    return (profile is None or profile.role != 'viewer') and all(
        can_access_plan(user, plan, 'can_export') for plan in plans)


def capabilities(user, plan=None):
    active = bool(user.is_authenticated and user.is_active)
    admin = is_administrator(user)
    create = active
    profile = application_profile(user)
    if profile is not None:
        create = active and profile.role in ('worker', 'administrator')
    elif active and not admin:
        roles = roles_for(user)
        create = not has_role_configuration(user) or roles.filter(can_create=True).exists()
    level, allowed_sector_id = (('full', '') if create else (None, '')) if plan is None else plan_edit_grant(user, plan)
    edit = level == 'full'
    add = level in ('add', 'sector', 'full')
    create_sectors = level in ('add', 'full')
    result = {key: edit for key in (
        'can_assign', 'can_change_excel', 'can_save_plan', 'can_save_pdf_plan',
        'can_change_plan', 'can_delete_plan', 'can_change_pdf_plan', 'can_delete_pdf_plan',
        'can_delete_cad_marker', 'can_delete_pdf_marker')}
    delete = user_can_delete_plans(user) if plan is None else can_delete_plan(user, plan)
    result.update(can_assign=add, can_save_plan=add, can_save_pdf_plan=add, can_edit_sectors=edit,
                  can_create_sectors=bool(create_sectors),
                  can_delete_plan=delete, can_delete_pdf_plan=delete,
                  can_view=active, can_import=active if profile is not None else bool(create),
                  can_create=bool(create), can_administer=admin,
                  can_create_category=admin or bool(profile and profile.role == 'worker' and active),
                  can_history=bool(create), can_export=bool(create))
    if plan is not None:
        result['can_export'] = can_access_plan(user, plan, 'can_export')
        result['can_copy_button'] = add
        result['can_manage_plan_permissions'] = can_manage_plan_permissions(user, plan)
        result['can_toggle_auto_save'] = can_toggle_auto_save(user, plan)
        result['allowed_sector_id'] = allowed_sector_id or None
    return result


def _target(view_name, kwargs):
    from .models import Motor, PdfMarker, Plan, PdfPlan, WorkbookDocument
    if 'plan_id' in kwargs:
        kind = kwargs.get('kind') or ('pdf' if 'pdf' in view_name or view_name == 'create_marker' else 'dxf')
        if kind not in ('pdf', 'dxf'):
            return None, None
        queryset = PdfPlan.objects.all() if kind == 'pdf' else Plan.objects.defer('svg')
        return get_object_or_404(queryset, pk=kwargs['plan_id']), None
    if 'motor_id' in kwargs or 'marker_id' in kwargs or 'button_id' in kwargs:
        key = next(key for key in ('motor_id', 'marker_id', 'button_id') if key in kwargs)
        model = Motor if key == 'motor_id' or kwargs.get('kind') == 'dxf' else PdfMarker
        queryset = model.objects.select_related('plan')
        if model is Motor:
            queryset = queryset.defer('plan__svg')
        return get_object_or_404(queryset, pk=kwargs[key]), None
    if 'workbook_id' in kwargs:
        return None, get_object_or_404(WorkbookDocument.objects.defer('content'), pk=kwargs['workbook_id'])
    return None, None


def api_permissions(*permissions, allow_add=False):
    def decorate(view):
        @wraps(view)
        @never_cache
        def wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated or not request.user.is_active:
                return JsonResponse({'error': 'Inicie sesión con su usuario de Django.'}, status=401)
            plan, document = _target(view.__name__, kwargs)
            button = plan if any(key in kwargs for key in ('motor_id', 'marker_id', 'button_id')) else None
            if button is not None:
                plan = button.plan
            plans = workbook_plans(document) if document is not None else []
            if plan is not None and not can_access_plan(request.user, plan):
                return JsonResponse({'error': 'No tiene acceso a este plano.'}, status=403)
            if any(not can_access_plan(request.user, p) for p in plans):
                return JsonResponse({'error': 'No tiene acceso al Excel de este plano.'}, status=403)
            if document is not None and not plans and request.method in ('GET', 'HEAD') and (document.is_motor or document.plan_mode == 'source'):
                from .models import SavedMotor
                if not (is_administrator(request.user) or document.updated_by_id == request.user.pk
                        or SavedMotor.objects.filter(workbook=document).exists()):
                    return JsonResponse({'error': 'No tiene acceso a este Excel.'}, status=403)
            mutation = request.method not in ('GET', 'HEAD', 'OPTIONS')
            local_action = view.__name__ in ('clear_local_project', 'refresh_project')
            profile = application_profile(request.user)
            if mutation and profile is not None and profile.role == 'viewer' and view.__name__ not in (
                    'import_pdf', 'upload_project', 'open_cloud_project', 'refresh_project', 'clear_local_project') and not (
                    view.__name__ in ('delete_plan', 'delete_pdf_plan', 'delete_cloud_project') and user_can_delete_plans(request.user)):
                return JsonResponse({'error': 'El espectador solo puede consultar e importar planos.'}, status=403)
            if mutation and plan is not None and view.__name__ in ('delete_plan', 'delete_pdf_plan'):
                if not can_delete_plan(request.user, plan):
                    return JsonResponse({'error': 'Solo el administrador principal o los usuarios autorizados pueden eliminar planos.'}, status=403)
            elif mutation and plan is not None and not local_action:
                allowed = can_edit_plan if allow_add else can_edit_plan_fully
                if not allowed(request.user, plan):
                    return JsonResponse({'error': 'Tu permiso sobre este plano no incluye esta acción.'}, status=403)
            if mutation and document is not None and not can_edit_workbook(request.user, document, plans=plans):
                return JsonResponse({'error': 'Necesitas edición total para modificar el Excel del plano.'}, status=403)
            if view.__name__ in ('import_pdf', 'upload_project') and not capabilities(request.user)['can_import']:
                return JsonResponse({'error': 'Su rol no permite crear planos.'}, status=403)
            if plan is not None and view.__name__ == 'download_project' and not can_access_plan(request.user, plan, 'can_export'):
                return JsonResponse({'error': 'Su rol no permite exportar este plano.'}, status=403)
            if view.__name__ in ('workbook_download', 'workbook_csv', 'motor_excel_download'):
                if not can_export_workbook(request.user, [plan] if plan is not None else plans):
                    return JsonResponse({'error': 'Su rol no permite exportar el Excel de este plano.'}, status=403)
            if permissions and plan is None and not request.user.has_perms(permissions):
                return JsonResponse({'error': 'No tiene permisos para realizar esta acción.'}, status=403)
            response = view(request, *args, **kwargs)
            if (plan is not None and plan.draft_of_id) or any(p.draft_of_id for p in plans) or view.__name__ == 'edit_plan_draft':
                response['X-Reloncavi-Transient'] = '1'
            if mutation and response.status_code < 300 and view.__name__ not in (
                    'save_project', 'edit_plan_draft', 'plan_edit_permissions', 'refresh_project', 'toggle_auto_save'):
                for changed_plan in ([plan] if plan is not None else plans):
                    if changed_plan.draft_of_id:
                        type(changed_plan).objects.filter(pk=changed_plan.pk).update(draft_dirty=True)
            if (view.__name__ != 'workbook_cells' and response.get('Content-Type', '').startswith('application/json')
                    and response.status_code < 300):
                data = json.loads(response.content)
                def attach(value, editable=False, target_plan=None):
                    if isinstance(value, dict):
                        if 'workbook_url' in value and 'kind' in value and 'id' in value:
                            from .models import Plan, PdfPlan
                            kind = PdfPlan if value['kind'] == 'pdf' else Plan
                            if (request.method in ('GET', 'HEAD') and isinstance(target_plan, kind)
                                    and target_plan.pk == value['id']):
                                obj = target_plan
                            elif view.__name__ in ('plans', 'list_pdf_plans') and 'permissions' in value:
                                # Plan lists already serialize their own permissions and carry no buttons.
                                obj = None
                            else:
                                queryset = kind.objects.all() if kind is PdfPlan else kind.objects.defer('svg')
                                obj = queryset.filter(pk=value['id']).first()
                            if obj:
                                value['permissions'] = capabilities(request.user, obj)
                                if ('markers' in value or 'motors' in value) and not obj.draft_of_id:
                                    from .live_plans import revision_token
                                    value['live_revision'] = revision_token(request.user, obj)
                                editable = value['permissions']['can_change_plan']
                                target_plan = obj
                        if value.pop('_plan_button', False):
                            value['can_edit'] = editable
                        for item in list(value.values()):
                            attach(item, editable, target_plan)
                    elif isinstance(value, list):
                        for item in value:
                            attach(item, editable, target_plan)
                attach(data, plan is not None and can_edit_plan_fully(request.user, plan), plan)
                response.content = json.dumps(data, ensure_ascii=False).encode('utf-8')
            return response
        @wraps(view)
        def dispatch(request, *args, **kwargs):
            from .live_plans import EDIT_VIEWS, edit
            if (request.method == 'POST'
                    and view.__name__ in EDIT_VIEWS and request.user.is_authenticated):
                return edit(request, wrapped, args, kwargs)
            return wrapped(request, *args, **kwargs)
        return dispatch
    return decorate
