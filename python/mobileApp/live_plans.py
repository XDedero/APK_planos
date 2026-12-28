"""Commit shared drawing operations and coalesce their portable cloud backups."""
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
import logging

from django.core.exceptions import ValidationError
from django.db import close_old_connections, transaction
from django.db.models import F
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .authorization import api_permissions
from .models import LivePlanState, PdfPlan, SavedProject
from .tenant_runtime import capture_workspace, workspace

_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix='plan-backup')
_lock = Lock()
_scheduled = set()

EDIT_VIEWS = {
    'project_display', 'plan_sectors', 'button_details', 'update_plan', 'create_cad_marker',
    'move_cad_marker', 'delete_cad_marker', 'motor_excel', 'update_pdf_plan', 'create_marker',
    'update_marker', 'delete_marker', 'assign_marker_workbook', 'workbook_save',
    'assign_plan_listing', 'plan_workbook',
}
IMMEDIATE_BACKUP_VIEWS = {
    'create_marker', 'delete_marker', 'plan_sectors', 'update_marker',
    'button_details', 'update_pdf_plan', 'assign_marker_workbook', 'workbook_save',
}


def target(plan):
    return {'pdf_plan_id' if isinstance(plan, PdfPlan) else 'cad_plan_id': plan.pk}


def queue_backup(state_id, immediate=False):
    company = workspace.get()
    key = (company.company_id if company else None, state_id)
    with _lock:
        if key in _scheduled:
            return
        _scheduled.add(key)

    def work():
        close_old_connections()
        succeeded = False
        try:
            for _ in range(10):
                backup(state_id)
                if not LivePlanState.objects.filter(pk=state_id, revision__gt=F('archived_revision')).exists():
                    break
            succeeded = True
        except Exception:
            logging.getLogger(__name__).exception('Pending drawing backup %s', state_id)
        finally:
            with _lock:
                _scheduled.discard(key)
            still_pending = False
            if succeeded:
                try:
                    still_pending = LivePlanState.objects.filter(
                        pk=state_id, revision__gt=F('archived_revision'),
                    ).exists()
                except Exception:
                    still_pending = False
            close_old_connections()
            if still_pending:
                queue_backup(state_id)

    _workers.submit(capture_workspace(work))


@transaction.atomic
def backup(state_id):
    from .project_views import persist_project

    state = LivePlanState.objects.filter(pk=state_id).first()
    if not state:
        return
    plan = state.pdf_plan or state.cad_plan
    if not plan:
        return
    plan = type(plan).objects.select_for_update().filter(pk=plan.pk).first()
    if not plan:
        return
    state.refresh_from_db()
    if state.archived_revision == state.revision:
        return
    target_revision = state.revision
    persist_project('pdf' if state.pdf_plan_id else 'dxf', plan, state.editor or plan.imported_by, live=True)
    LivePlanState.objects.filter(pk=state.pk).update(archived_revision=target_revision)


def changed(plan, user, immediate=False):
    state, _ = LivePlanState.objects.get_or_create(**target(plan))
    LivePlanState.objects.filter(pk=state.pk).update(revision=F('revision') + 1, editor=user)
    state.refresh_from_db(fields=['revision'])
    if immediate:
        transaction.on_commit(lambda pk=state.pk: queue_backup(pk, immediate=True))
    else:
        transaction.on_commit(lambda pk=state.pk: queue_backup(pk))
    return state.revision


def resume_backups(pdf_plan_ids=None):
    qs = LivePlanState.objects.filter(revision__gt=F('archived_revision'))
    if pdf_plan_ids is not None:
        qs = qs.filter(pdf_plan_id__in=pdf_plan_ids)
    for pk in qs.values_list('pk', flat=True)[:50]:
        transaction.on_commit(lambda pk=pk: queue_backup(pk))


def edit(request, view, args, kwargs):
    from .authorization import _target, can_access_plan, workbook_plans
    from .project_service import plan_model
    from .project_views import project_sync_receipt

    if (view.__name__ in ('assign_plan_listing', 'assign_marker_workbook', 'motor_excel')
            and request.FILES.get('file') and request.POST.get('action') == 'inspect'):
        return view(request, *args, **kwargs)

    with transaction.atomic():
        header = request.headers.get('X-Live-Plan')
        if header:
            # Bind queued operations to the original object, even when a numeric ID was reused.
            kind, _, key = header.partition('/')
            if kind not in ('pdf', 'dxf'):
                return JsonResponse({'error': 'Plano no válido.'}, status=400)
            plan = get_object_or_404(plan_model(kind).objects.select_for_update().defer(
                *(['svg'] if kind == 'dxf' else [])), cloud_key=key, draft_of__isnull=True)
            if not can_access_plan(request.user, plan):
                transaction.set_rollback(True)
                return JsonResponse({'error': 'No tiene acceso al plano.'}, status=403)
            try:
                receipt, new = project_sync_receipt(request.user, request.headers.get('X-Live-Token'))
            except ValidationError:
                transaction.set_rollback(True)
                return JsonResponse({'error': 'Identificador de operación no válido.'}, status=400)
            if not new:
                if receipt.kind != kind or receipt.plan_id != plan.pk:
                    transaction.set_rollback(True)
                    return JsonResponse({'error': 'La operación pertenece a otro plano.'}, status=409)
                rev = LivePlanState.objects.filter(**target(plan)).values_list('revision', flat=True).first() or 0
                headers = {'X-Live-Applied': str(receipt.token)}
                if rev:
                    headers['X-Live-Revision'] = str(rev)
                return JsonResponse({'already_applied': True}, headers=headers)
            if not plan.auto_save:
                plan.auto_save = True
                plan.save(update_fields=['auto_save'])
        obj, book = _target(view.__name__, kwargs)
        if any(k in kwargs for k in ('motor_id', 'marker_id', 'button_id')):
            obj = obj.plan
        related = [obj] if obj else workbook_plans(book) if book else []
        if header and plan not in related:
            transaction.set_rollback(True)
            return JsonResponse({'error': 'El elemento ya no pertenece al plano.'}, status=409)
        if not header:
            for related_plan in related:
                if not related_plan.draft_of_id:
                    locked_plan = get_object_or_404(
                        type(related_plan).objects.select_for_update().only('pk', 'auto_save'),
                        pk=related_plan.pk,
                    )
                    if not locked_plan.auto_save:
                        locked_plan.auto_save = True
                        locked_plan.save(update_fields=['auto_save'])
                        related_plan.auto_save = True
        response = view(request, *args, **kwargs)
        if response.status_code >= 300:
            transaction.set_rollback(True)
            return response
        if header:
            receipt.kind, receipt.plan_id = kind, plan.pk
            receipt.save(update_fields=['kind', 'plan_id'])
            response['X-Live-Applied'] = str(receipt.token)
        latest_revision = 0
        immediate = view.__name__ in IMMEDIATE_BACKUP_VIEWS
        for related_plan in related:
            if not related_plan.draft_of_id:
                if not related_plan.auto_save:
                    related_plan.auto_save = True
                    type(related_plan).objects.filter(pk=related_plan.pk).update(auto_save=True)
                latest_revision = max(latest_revision, changed(related_plan, request.user, immediate=immediate))
        if latest_revision:
            response['X-Live-Revision'] = str(latest_revision)
        return response


def revision_token(user, plan, state=None):
    from .authorization import plan_edit_grant
    if state is None:
        state = LivePlanState.objects.filter(**target(plan)).values('revision').first()
    rev = state['revision'] if state else 0
    level, allowed_sector = plan_edit_grant(user, plan)
    return f'{rev}.{int(bool(plan.auto_save))}.{level or ""}.{allowed_sector}'


@require_GET
@never_cache
def changes(request, kind, plan_id):
    from .authorization import can_access_plan, capabilities
    from .pdf_views import pdf_data
    from .project_service import plan_model
    from .views import plan_data

    if not request.user.is_authenticated or kind not in ('dxf', 'pdf'):
        return HttpResponse(status=403)
    base_fields = ('id', 'auto_save', 'sectors', 'cloud_key', 'draft_of_id', 'imported_by_id', 'owner_username')
    if kind == 'pdf':
        base_fields = (*base_fields, 'cloud_origin')
    plan = get_object_or_404(plan_model(kind).objects.only(*base_fields), pk=plan_id, draft_of__isnull=True)
    if not can_access_plan(request.user, plan):
        return HttpResponse(status=403)
    state = LivePlanState.objects.filter(**target(plan)).values('pk', 'revision', 'archived_revision').first()
    if state and state['revision'] != state['archived_revision']:
        transaction.on_commit(lambda pk=state['pk']: queue_backup(pk))
    revision = revision_token(request.user, plan, state=state)
    if request.GET.get('since') == revision:
        return HttpResponse(status=204)
    full_plan = get_object_or_404(
        plan_model(kind).objects.select_related('workbook', 'listing', 'imported_by').defer(
            *(['svg'] if kind == 'dxf' else []),
        ),
        pk=plan.pk,
    )
    data = pdf_data(full_plan) if kind == 'pdf' else plan_data(full_plan, detail=True)
    data['permissions'] = capabilities(request.user, full_plan)
    for button in data.get('markers', data.get('motors', [])):
        button['can_edit'] = data['permissions']['can_change_plan']
    return JsonResponse({'revision': revision, 'plan': data})


@require_POST
@api_permissions()
def toggle_auto_save(request, kind, plan_id):
    from .authorization import can_edit_plan_fully, owns_plan
    from .access import is_administrator
    from .pdf_views import error_response, json_body, pdf_data
    from .plan_drafts import PERMISSION_CHANGED, publish_draft
    from .project_views import get_plan, persist_project
    from .views import plan_data

    target_plan = get_plan(kind, plan_id)
    original = target_plan.draft_of if target_plan.draft_of_id else target_plan
    if not (can_edit_plan_fully(request.user, original) and (is_administrator(request.user) or owns_plan(request.user, original))):
        return error_response('Solo un administrador o el dueño del plano puede cambiar el auto guardado.', status=403)
    try:
        enabled = json_body(request).get('auto_save')
        if type(enabled) is not bool:
            raise ValidationError('Indique si desea mantener el auto guardado.')
        if not enabled:
            return error_response('El auto guardado es obligatorio en todos los planos y no puede desactivarse.', status=400)
        with transaction.atomic():
            original = get_object_or_404(type(original).objects.select_for_update(), pk=original.pk)
            published_dirty = False
            if target_plan.draft_of_id == original.pk and target_plan.draft_user_id == request.user.pk:
                working = get_object_or_404(type(target_plan).objects.select_for_update(), pk=target_plan.pk)
                published_dirty = bool(working.draft_dirty)
                if published_dirty:
                    original = publish_draft(working, request.user)
                original.drafts.filter(draft_user=request.user).delete()
            original.drafts.update(draft_version=PERMISSION_CHANGED)
            original.auto_save = True
            original.save(update_fields=['auto_save'])
            needs_sync_save = published_dirty or not SavedProject.objects.filter(**target(original)).exists()
            state, _ = LivePlanState.objects.get_or_create(**target(original))
            was_archived = state.revision == state.archived_revision
            LivePlanState.objects.filter(pk=state.pk).update(revision=F('revision') + 1, editor=request.user)
            state.refresh_from_db()
            if needs_sync_save:
                persist_project(kind, original, request.user, live=True)
                LivePlanState.objects.filter(pk=state.pk).update(archived_revision=state.revision)
            elif was_archived:
                LivePlanState.objects.filter(pk=state.pk).update(archived_revision=state.revision)
            elif state.revision != state.archived_revision:
                transaction.on_commit(lambda pk=state.pk: queue_backup(pk))
            plan_payload = pdf_data(original) if kind == 'pdf' else plan_data(original, detail=True)
            return JsonResponse({'auto_save': True, 'plan': plan_payload})
    except ValidationError as exc:
        return error_response(exc, status=409 if getattr(exc, 'code', '') == 'draft_conflict' else 400)
