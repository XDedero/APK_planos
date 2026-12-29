"""A common saved-plan library, plan-level motor lists and portable projects."""

from copy import copy
import csv
from io import BytesIO, StringIO
from pathlib import Path
from time import perf_counter
from uuid import UUID

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import FileResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST
from openpyxl import load_workbook

from .access import api_permissions, capabilities, can_access_plan, can_delete_plan, is_administrator, user_can_delete_plans
from .authorization import plan_owner_username
from .models import Motor, PdfPlan, Plan, PlanEditGrant, ProjectSyncReceipt, SavedProject, WorkbookDocument
from .pdf_views import error_response, json_body, pdf_data, unavailable_workbook, uploaded_document, workbook_data
from .project_service import export_project, import_project, plan_model
from .workbook_service import positive_integer, formatted_value


def get_plan(kind, plan_id):
    try:
        return get_object_or_404(plan_model(kind), pk=plan_id)
    except ValidationError:
        from django.http import Http404
        raise Http404


def plan_listing(queryset):
    return queryset.select_related('workbook', 'saved_project', 'imported_by').defer(
        'saved_project__content', 'saved_project__cloud_receipt', 'workbook__content',
    ).prefetch_related('workbook__plan_sheets')


def project_plan_data(kind, plan, document, *, detail=True):
    from .display_settings import clean_display
    from .plan_workbook import workspace_data
    original = plan.draft_of if plan.draft_of_id else plan
    username = plan_owner_username(original)
    if username == 'remote-owner-unknown':
        owner_name = ''
    else:
        owner_name = username
        if username:
            owner = original.imported_by
            if not owner or owner.get_username() != username:
                owner = get_user_model().objects.filter(username=username).first()
            if owner:
                owner_name = owner.get_full_name() or username
    try:
        saved = original.saved_project
    except SavedProject.DoesNotExist:
        saved = None
    return {
        'owner_name': owner_name,
        'auto_save': bool(original.auto_save),
        'auto_save_url': reverse('plan_auto_save', args=[kind, plan.pk]),
        'live_changes_url': reverse('live_plan_changes', args=[kind, original.pk]),
        'sectors': plan.sectors,
        'sectors_url': reverse('plan_sectors', args=[kind, plan.pk]),
        'display_settings': clean_display(plan.display_settings),
        'display_url': reverse('project_display', args=[kind, plan.pk]),
        'kind': kind, 'saved_at': saved.saved_at.isoformat() if saved else None,
        'is_draft': bool(plan.draft_of_id),
        'draft_version': plan.draft_version if plan.draft_of_id else None,
        'has_pending_changes': plan.draft_dirty,
        'draft_stale': bool(plan.draft_of_id and plan.draft_version != (saved.saved_at.isoformat() if saved else '')),
        'original_plan_id': original.pk,
        'published_detail_url': reverse('detail_pdf' if kind == 'pdf' else 'plan_detail', args=[original.pk]),
        'draft_url': reverse('edit_plan_draft', args=[kind, original.pk]),
        'permissions_url': reverse('plan_edit_permissions', args=[kind, original.pk]),
        'delete_url': reverse('delete_pdf_plan' if kind == 'pdf' else 'delete_plan', args=[original.pk]),
        'project_version': saved.saved_at.isoformat() if saved else '',
        'cloud_status': saved.cloud_status if saved else 'local',
        'cloud_error': public_cloud_error(saved.cloud_error) if saved else '',
        'cloud_stage': saved.cloud_stage if saved else 'local',
        'cloud_progress': saved.cloud_progress if saved else 0,
        'version_url': reverse('project_version', args=[kind, plan.pk]),
        'refresh_url': reverse('refresh_project', args=[kind, plan.pk]),
        'cloud_key': original.cloud_key,
        'cloud_origin': getattr(plan, 'cloud_origin', ''),
        'save_project_url': reverse('save_project', args=[kind, plan.pk]),
        'export_project_url': reverse('download_project', args=[kind, plan.pk]),
        'assign_listing_url': reverse('assign_plan_listing', args=[kind, plan.pk]),
        'workbook_url': reverse('plan_workbook', args=[kind, plan.pk]),
        **workspace_data(plan, document=document, summary=not detail, allow_unavailable=True),
    }


@require_POST
@api_permissions()
def project_display(request, kind, plan_id):
    from .display_settings import clean_display, clean_shape, clean_button_scale
    from .plan_workbook import markers
    plan = get_plan(kind, plan_id)
    try:
        data = json_body(request)
        if 'display_settings' in data:
            plan.display_settings = clean_display(data['display_settings'])
            plan.save(update_fields=['display_settings'])
        if 'button_id' in data:
            marker = get_object_or_404(markers(plan), pk=positive_integer(data['button_id'], 'Botón'))
            if 'button_scale' in data:
                marker.button_scale = clean_button_scale(data['button_scale'])
                marker.save(update_fields=['button_scale'])
                return JsonResponse({'button_scale': marker.button_scale})
            values = {}
            for key in ('area_radius_x', 'area_radius_y'):
                value = data.get(key, .05)
                from .project_service import finite
                if not finite(value) or not 0 < value <= 1:
                    raise ValidationError('El tamaño del área debe ser mayor que 0 y hasta 100 %.')
                values[key] = value
            if type(data.get('has_area')) is not bool:
                raise ValidationError('Indique si desea mostrar el área.')
            values.update(has_area=data['has_area'], area_shape=clean_shape(data.get('area_shape', 'ellipse')))
            for key, value in values.items():
                setattr(marker, key, value)
            marker.save(update_fields=list(values))
        return JsonResponse({'display_settings': plan.display_settings})
    except ValidationError as exc:
        return error_response(exc)


def public_cloud_error(message):
    # Saved projects can retain an error recorded by an older version.
    if 'Supabase' in message and 'CLI' in message:
        return 'No se pudo consultar la base de datos. Revisa la conexión y los permisos.'
    return message.replace('Google Drive', 'la nube').replace('Drive', 'la nube').replace('Supabase', 'la base de datos')


def local_copy_data(kind, plan, user, marker_count=None):
    if marker_count is None:
        marker_count = getattr(plan, 'marker_count', None)
    if marker_count is None and kind == 'pdf' and hasattr(plan, 'markers'):
        try:
            marker_count = plan.markers.count()
        except Exception:
            marker_count = None
    return {
        'plan_id': plan.pk, 'kind': kind, 'name': plan.name,
        'auto_save': bool(plan.auto_save),
        'marker_count': marker_count,
        'permissions': capabilities(user, plan),
        'cloud_key': plan.cloud_key, 'cloud_origin': getattr(plan, 'cloud_origin', ''),
        'detail_url': reverse('detail_pdf' if kind == 'pdf' else 'plan_detail', args=[plan.pk]),
        'clear_url': reverse('clear_local_project', args=[kind, plan.pk]) if can_clear_local(kind, plan, user) else None,
    }


def saved_data(saved, user, live_states=None, marker_counts=None):
    kind = 'pdf' if saved.pdf_plan_id else 'dxf'
    plan = saved.pdf_plan if saved.pdf_plan_id else saved.cad_plan
    live_rev, live_arch = (live_states or {}).get((kind, plan.pk), (0, 0))
    marker_count = (marker_counts.get(plan.pk, 0) if (marker_counts is not None and kind == 'pdf') else None)
    return {
        **local_copy_data(kind, plan, user, marker_count=marker_count), 'id': saved.pk,
        'date': saved.saved_at.isoformat(),
        'cloud_status': saved.cloud_status, 'cloud_error': public_cloud_error(saved.cloud_error),
        'cloud_stage': saved.cloud_stage, 'cloud_progress': saved.cloud_progress,
        'live_revision': live_rev, 'live_archived_revision': live_arch,
        'export_url': reverse('download_saved_project', args=[saved.pk]),
        'delete_url': reverse('delete_pdf_plan' if kind == 'pdf' else 'delete_plan', args=[plan.pk]),
    }


@require_GET
@api_permissions()
def saved_projects(request):
    mine = request.GET.get('mine') == '1'
    status_only = request.GET.get('status') == '1'
    if mine and not capabilities(request.user)['can_history']:
        return error_response('El espectador no tiene historial de planos creados.', 403)
    from .terminal_monitor import retry_cloud_registrations
    projects = SavedProject.objects.select_related('cad_plan', 'pdf_plan').only(
        'id', 'cad_plan_id', 'pdf_plan_id', 'saved_at',
        'cloud_status', 'cloud_error', 'cloud_stage', 'cloud_progress',
        'cad_plan__id', 'cad_plan__name', 'cad_plan__cloud_key', 'cad_plan__imported_by_id',
        'cad_plan__owner_username', 'cad_plan__draft_of_id', 'cad_plan__auto_save',
        'pdf_plan__id', 'pdf_plan__name', 'pdf_plan__cloud_key', 'pdf_plan__cloud_origin', 'pdf_plan__imported_by_id',
        'pdf_plan__owner_username', 'pdf_plan__draft_of_id', 'pdf_plan__auto_save',
    )
    if mine:
        from django.db.models import Q
        username = request.user.get_username()
        projects = projects.filter(
            Q(cad_plan__owner_username=username) | Q(pdf_plan__owner_username=username) |
            Q(cad_plan__imported_by=request.user, cad_plan__owner_username='') |
            Q(pdf_plan__imported_by=request.user, pdf_plan__owner_username='', pdf_plan__cloud_origin=''))
    availability = {}
    try:
        for kind, model in (('pdf', PdfPlan), ('dxf', Plan)):
            value = request.GET.get(kind)
            if value is not None:
                if not value.isascii() or not value.isdecimal() or len(value) > 19:
                    raise ValidationError('Plano debe ser un entero válido mayor que cero.')
                plan_id = positive_integer(int(value), 'Plano', maximum=2**63 - 1)
                availability[kind] = {'id': plan_id, 'exists': model.objects.filter(pk=plan_id).exists()}
    except ValidationError as exc:
        return error_response(exc)
    if status_only:
        from django.db.models import Q
        selected = Q(pk__in=[])
        for kind, state in availability.items():
            selected |= Q(**{'pdf_plan_id' if kind == 'pdf' else 'cad_plan_id': state['id']})
        projects = projects.filter(selected)
    from .live_plans import resume_backups
    resume_backups([availability['pdf']['id']] if (status_only and 'pdf' in availability and 'dxf' not in availability) else None)
    retry_cloud_registrations(projects.values('pk') if status_only else None)
    from .authorization import prefetch_plan_edit_keys
    project_list = list(projects)
    if not status_only or project_list:
        prefetch_plan_edit_keys(request.user)
    pdf_ids = [item.pdf_plan_id for item in project_list if item.pdf_plan_id]
    cad_ids = [item.cad_plan_id for item in project_list if item.cad_plan_id]
    if status_only:
        if 'pdf' in availability and availability['pdf']['id'] not in pdf_ids:
            pdf_ids.append(availability['pdf']['id'])
        if 'dxf' in availability and availability['dxf']['id'] not in cad_ids:
            cad_ids.append(availability['dxf']['id'])
    live_states = {}
    marker_counts = {}
    if pdf_ids or cad_ids:
        from django.db.models import Count, Q
        from .models import LivePlanState, PdfMarker
        for st in LivePlanState.objects.filter(
            Q(pdf_plan_id__in=pdf_ids) | Q(cad_plan_id__in=cad_ids)
        ).values('pdf_plan_id', 'cad_plan_id', 'revision', 'archived_revision'):
            if st['pdf_plan_id']:
                live_states[('pdf', st['pdf_plan_id'])] = (st['revision'], st['archived_revision'])
            if st['cad_plan_id']:
                live_states[('dxf', st['cad_plan_id'])] = (st['revision'], st['archived_revision'])
        if not status_only and pdf_ids:
            for row in PdfMarker.objects.filter(plan_id__in=pdf_ids).values('plan_id').annotate(c=Count('id')):
                marker_counts[row['plan_id']] = row['c']
    if status_only:
        for kind, state in availability.items():
            rev, arch = live_states.get((kind, state['id']), (0, 0))
            state['live_revision'] = rev
            state['live_archived_revision'] = arch
    from django.conf import settings
    # Check working plans as well as saved copies: a newly imported plan is
    # intentionally absent from the library until the user saves it.
    return JsonResponse({'plans': [saved_data(saved, request.user, live_states, marker_counts) for saved in project_list
                                  if can_access_plan(request.user, saved.pdf_plan if saved.pdf_plan_id else saved.cad_plan)],
                         'cached': [] if mine or status_only else cached_projects(request.user), 'availability': availability,
                         'cloud_mode': bool(settings.PLANOS_CLOUD_MODE or getattr(settings, 'PLANOS_ANDROID', False)),
                         'can_delete_plans': None if status_only else user_can_delete_plans(request.user)})


def cached_projects(user):
    plans = PdfPlan.objects.exclude(cloud_origin='').filter(saved_project__isnull=True, draft_of__isnull=True).only(
        'id', 'name', 'auto_save', 'cloud_key', 'cloud_origin', 'owner_username', 'imported_by_id', 'imported_at', 'draft_of_id')
    return [{**local_copy_data('pdf', plan, user), 'date': plan.imported_at.isoformat(),
             'export_url': reverse('download_project', args=['pdf', plan.pk])} for plan in plans if can_access_plan(user, plan)]


def can_clear_local(kind, plan, user):
    from django.conf import settings
    if getattr(plan, 'draft_of_id', None):
        return False
    if settings.PLANOS_CLOUD_MODE:
        return False
    from .authorization import application_profile
    if application_profile(user) is not None:
        return can_delete_plan(user, plan)
    return can_delete_plan(user, plan) or (
        kind == 'pdf' and bool(plan.cloud_origin) and plan.imported_by_id == user.pk and not hasattr(plan, 'saved_project')
    )


def clear_plan_files(kind, plan):
    from .models import PdfMarker
    files = [(plan.source.storage, plan.source.name)] if plan.source else []
    if kind == 'dxf':
        files.extend((motor.excel.storage, motor.excel.name) for motor in plan.motors.all() if motor.excel)
    workbook_ids = {plan.workbook_id, plan.listing_id} - {None}
    plan._keep_cloud = True
    with transaction.atomic():
        plan.delete()
        if workbook_ids:
            WorkbookDocument.objects.filter(
                pk__in=workbook_ids, pdf_workspaces__isnull=True, pdf_listings__isnull=True,
                cad_workspaces__isnull=True, cad_listings__isnull=True, markers__isnull=True, motors__isnull=True,
                saved_motor__isnull=True,
            ).exclude(
                pk__in=PdfMarker.objects.filter(source_workbook_id__isnull=False).values('source_workbook_id'),
            ).exclude(
                pk__in=Motor.objects.filter(source_workbook_id__isnull=False).values('source_workbook_id'),
            ).delete()
        for storage, name in files:
            transaction.on_commit(lambda storage=storage, name=name: storage.delete(name))


def permanently_delete_plan_records(plans, *, keep_cloud=False, extra_cloud_keys=(), extra_cloud_origins=(), extra_plan_names=()):
    """Permanently delete PDF/DXF plans and all local DB/storage artifacts with no tombstones."""
    from django.db.models import Q
    from .device_push import push_worker_wakeup
    from .maintenance_alerts import touch_inboxes
    from .maintenance_reports import cleanup_report, mark_for_cleanup
    from .models import (
        DefectRepair, LatestMaintenance, LivePlanState, MaintenanceNotification,
        MaintenancePartUsage, MaintenanceSubmission, PdfMarker, ResolvedDefect,
    )
    from .repair_evidence import release_evidence
    from .spare_parts import confirm_maintenance_parts, restore_maintenance_parts

    target_plans = list({(type(plan), plan.pk): plan for plan in plans}.values())
    extra_keys = {key.strip() for key in extra_cloud_keys if isinstance(key, str) and key.strip()}
    extra_origins = {origin.strip() for origin in extra_cloud_origins if isinstance(origin, str) and origin.strip()}
    extra_names = {name.strip() for name in extra_plan_names if isinstance(name, str) and name.strip()}
    if not target_plans and not extra_keys and not extra_origins and not extra_names:
        return []
    deleted_ids = [plan.pk for plan in target_plans]
    pdf_targets = [plan for plan in target_plans if isinstance(plan, PdfPlan)]
    cad_targets = [plan for plan in target_plans if isinstance(plan, Plan)]

    def expand_with_drafts(model, targets):
        published = [plan for plan in targets if not plan.draft_of_id]
        pub_ids = [plan.pk for plan in published]
        drafts = list(model.objects.filter(draft_of_id__in=pub_ids)) if pub_ids else []
        all_items = list({plan.pk: plan for plan in (*targets, *drafts)}.values())
        return published, pub_ids, all_items, [plan.pk for plan in all_items]

    pdf_pub, pdf_pub_ids, pdf_all, pdf_all_ids = expand_with_drafts(PdfPlan, pdf_targets)
    cad_pub, cad_pub_ids, cad_all, cad_all_ids = expand_with_drafts(Plan, cad_targets)
    all_plans = [*pdf_all, *cad_all]
    published_plans = [*pdf_pub, *cad_pub]

    source_files = [(plan.source.storage, plan.source.name) for plan in all_plans if plan.source]
    if cad_all_ids:
        source_files.extend(
            (motor.excel.storage, motor.excel.name)
            for motor in Motor.objects.filter(plan_id__in=cad_all_ids) if motor.excel
        )
    workbook_ids = set()
    for plan in all_plans:
        if plan.workbook_id:
            workbook_ids.add(plan.workbook_id)
        if plan.listing_id:
            workbook_ids.add(plan.listing_id)
    if pdf_all_ids:
        for wb_id, src_id in PdfMarker.objects.filter(plan_id__in=pdf_all_ids).values_list('workbook_id', 'source_workbook_id'):
            if wb_id:
                workbook_ids.add(wb_id)
            if src_id:
                workbook_ids.add(src_id)
    if cad_all_ids:
        for wb_id, src_id in Motor.objects.filter(plan_id__in=cad_all_ids).values_list('workbook_id', 'source_workbook_id'):
            if wb_id:
                workbook_ids.add(wb_id)
            if src_id:
                workbook_ids.add(src_id)

    published_keys = {plan.cloud_key for plan in published_plans if getattr(plan, 'cloud_key', '')} | extra_keys
    published_plan_names = {plan.name.strip() for plan in published_plans if getattr(plan, 'name', '') and plan.name.strip()} | extra_names
    _ = extra_origins
    maintenance_keys = set()
    marker_repair_ids = set()
    if pdf_pub_ids:
        maintenance_keys.update(
            PdfMarker.objects.filter(plan_id__in=pdf_pub_ids, maintenance_key__isnull=False)
            .values_list('maintenance_key', flat=True)
        )
        for defects in PdfMarker.objects.filter(plan_id__in=pdf_pub_ids).values_list('maintenance_defects', flat=True):
            for row in (defects or []):
                raw_id = row.get('repair_id') if isinstance(row, dict) else None
                if raw_id:
                    try:
                        marker_repair_ids.add(UUID(str(raw_id)))
                    except (TypeError, ValueError):
                        pass
    if cad_pub_ids:
        maintenance_keys.update(
            Motor.objects.filter(plan_id__in=cad_pub_ids, maintenance_key__isnull=False)
            .values_list('maintenance_key', flat=True)
        )
        for defects in Motor.objects.filter(plan_id__in=cad_pub_ids).values_list('maintenance_defects', flat=True):
            for row in (defects or []):
                raw_id = row.get('repair_id') if isinstance(row, dict) else None
                if raw_id:
                    try:
                        marker_repair_ids.add(UUID(str(raw_id)))
                    except (TypeError, ValueError):
                        pass

    for plan in target_plans:
        if keep_cloud:
            plan._keep_cloud = True
        else:
            plan._force_cloud_delete = True
        plan.delete()

    remaining_keys = set()
    if published_keys:
        remaining_keys.update(PdfPlan.objects.filter(cloud_key__in=published_keys).values_list('cloud_key', flat=True))
        remaining_keys.update(Plan.objects.filter(cloud_key__in=published_keys).values_list('cloud_key', flat=True))
    orphan_keys = published_keys - remaining_keys
    if orphan_keys:
        PlanEditGrant.objects.filter(cloud_key__in=orphan_keys).delete()

    if pdf_all_ids:
        ProjectSyncReceipt.objects.filter(kind='pdf', plan_id__in=pdf_all_ids).delete()
        LivePlanState.objects.filter(pdf_plan_id__in=pdf_all_ids).delete()
    if cad_all_ids:
        ProjectSyncReceipt.objects.filter(kind='dxf', plan_id__in=cad_all_ids).delete()
        LivePlanState.objects.filter(cad_plan_id__in=cad_all_ids).delete()

    remaining_plan_names = set()
    if published_plan_names:
        remaining_plan_names.update(
            PdfPlan.objects.filter(name__in=published_plan_names, draft_of__isnull=True)
            .values_list('name', flat=True)
        )
        remaining_plan_names.update(
            Plan.objects.filter(name__in=published_plan_names, draft_of__isnull=True)
            .values_list('name', flat=True)
        )
    orphan_plan_names = {name for name in (published_plan_names - remaining_plan_names) if name}

    def _only_orphan_mkeys(candidates):
        values = {key for key in candidates if key}
        if not values:
            return set()
        still_used = set(
            PdfMarker.objects.filter(maintenance_key__in=values, plan__draft_of__isnull=True)
            .values_list('maintenance_key', flat=True)
        )
        still_used.update(
            Motor.objects.filter(maintenance_key__in=values, plan__draft_of__isnull=True)
            .values_list('maintenance_key', flat=True)
        )
        return values - still_used

    orphan_maintenance_keys = _only_orphan_mkeys(maintenance_keys)

    affected_recipients = set()
    repair_filter = Q()
    if orphan_keys:
        repair_filter |= Q(plan_key__in=orphan_keys)
    if orphan_maintenance_keys:
        repair_filter |= Q(maintenance_key__in=orphan_maintenance_keys)
    if marker_repair_ids:
        repair_filter |= Q(pk__in=marker_repair_ids)
    if orphan_plan_names:
        repair_filter |= Q(plan_name__in=orphan_plan_names)
    repairs = list(DefectRepair.objects.filter(repair_filter)) if repair_filter else []
    repair_ids = [task.pk for task in repairs]
    if repairs:
        orphan_maintenance_keys |= _only_orphan_mkeys(task.maintenance_key for task in repairs)

    live_marker_keys_for_names = set()
    if orphan_plan_names:
        live_marker_keys_for_names.update(
            PdfMarker.objects.filter(plan__draft_of__isnull=True, maintenance_key__isnull=False)
            .values_list('maintenance_key', flat=True)
        )
        live_marker_keys_for_names.update(
            Motor.objects.filter(plan__draft_of__isnull=True, maintenance_key__isnull=False)
            .values_list('maintenance_key', flat=True)
        )
    sub_filter = Q()
    if orphan_maintenance_keys:
        sub_filter |= Q(maintenance_key__in=orphan_maintenance_keys)
    if orphan_plan_names:
        if live_marker_keys_for_names:
            sub_filter |= (Q(plan_name__in=orphan_plan_names) & ~Q(maintenance_key__in=live_marker_keys_for_names))
        else:
            sub_filter |= Q(plan_name__in=orphan_plan_names)
    submissions = list(MaintenanceSubmission.objects.filter(sub_filter)) if sub_filter else []
    if submissions:
        orphan_maintenance_keys |= _only_orphan_mkeys(report.maintenance_key for report in submissions)

    if repairs:
        repair_notices = MaintenanceNotification.objects.filter(repair_id__in=repair_ids)
        affected_recipients.update(repair_notices.values_list('recipient_id', flat=True))
        repair_notices.delete()
        for task in repairs:
            if task.assignee_id:
                affected_recipients.add(task.assignee_id)
            if task.assigned_by_id:
                affected_recipients.add(task.assigned_by_id)
            release_evidence(task)
        MaintenancePartUsage.objects.filter(repair_id__in=repair_ids).delete()
        ResolvedDefect.objects.filter(pk__in=repair_ids).delete()
        DefectRepair.objects.filter(pk__in=repair_ids).delete()

    if submissions:
        for report in submissions:
            review_notices = MaintenanceNotification.objects.filter(review_report=report)
            affected_recipients.update(review_notices.values_list('recipient_id', flat=True))
            if report.submitted_by_id:
                affected_recipients.add(report.submitted_by_id)
            if report.status == MaintenanceSubmission.Status.UPLOADING:
                restore_maintenance_parts(
                    submission=report,
                    note=f'Devolución de mantención: {report.button_name or ""}'.strip(),
                )
            elif report.status == MaintenanceSubmission.Status.PENDING:
                confirm_maintenance_parts(submission=report)
            MaintenancePartUsage.objects.filter(submission=report).delete()
            review_notices.delete()
            if report.drive_images:
                mark_for_cleanup(report, restore_parts=False)
                transaction.on_commit(lambda r=report: cleanup_report(r))
            else:
                report.delete()

    if orphan_maintenance_keys:
        MaintenancePartUsage.objects.filter(maintenance_key__in=orphan_maintenance_keys).delete()

    notice_filter = Q()
    if orphan_maintenance_keys:
        notice_filter |= Q(maintenance_key__in=orphan_maintenance_keys)
    if orphan_plan_names:
        notice_filter |= (Q(plan_name__in=orphan_plan_names) & ~Q(kind=MaintenanceNotification.Kind.LOW_STOCK))
    if notice_filter:
        plan_notices = MaintenanceNotification.objects.filter(notice_filter)
        affected_recipients.update(plan_notices.values_list('recipient_id', flat=True))
        plan_notices.delete()

    if orphan_maintenance_keys:
        LatestMaintenance.objects.filter(pk__in=orphan_maintenance_keys).delete()

    if affected_recipients:
        touch_inboxes(affected_recipients)
        transaction.on_commit(push_worker_wakeup.set)

    if workbook_ids:
        WorkbookDocument.objects.filter(
            pk__in=workbook_ids,
            pdf_workspaces__isnull=True,
            pdf_listings__isnull=True,
            cad_workspaces__isnull=True,
            cad_listings__isnull=True,
            markers__isnull=True,
            motors__isnull=True,
            saved_motor__isnull=True,
        ).exclude(
            pk__in=PdfMarker.objects.filter(source_workbook_id__isnull=False).values('source_workbook_id'),
        ).exclude(
            pk__in=Motor.objects.filter(source_workbook_id__isnull=False).values('source_workbook_id'),
        ).delete()

    for storage, name in source_files:
        transaction.on_commit(lambda storage=storage, name=name: storage.delete(name))
    return deleted_ids


@require_POST
@api_permissions()
def clear_local_project(request, kind, plan_id):
    from django.db.models import F
    from .models import LivePlanState
    plan = get_plan(kind, plan_id)
    if not can_clear_local(kind, plan, request.user):
        return error_response('No tiene permiso para limpiar esta copia.', status=403)
    model = plan_model(kind)
    fk_field = 'pdf_plan' if kind == 'pdf' else 'cad_plan'
    with transaction.atomic():
        locked = get_object_or_404(model.objects.select_for_update(), pk=plan.pk)
        has_pending = (
            SavedProject.objects.filter(
                **{fk_field: locked, 'cloud_status__in': ('pending', 'uploaded', 'partial', 'error')},
            ).exists()
            or LivePlanState.objects.filter(**{fk_field: locked, 'revision__gt': F('archived_revision')}).exists()
            or locked.drafts.filter(draft_dirty=True).exists()
        )
        if has_pending:
            return error_response('Este plano tiene cambios pendientes de sincronizar y no se puede limpiar.', status=409)
        clear_plan_files(kind, locked)
    return JsonResponse({'deleted': True})


@require_GET
@api_permissions()
def cloud_projects(request):
    from .cloud_projects import CloudUnavailable, list_cloud_projects, project_title

    can_delete = user_can_delete_plans(request.user)
    try:
        return JsonResponse({
            'plans': [
                {'id': project['id'], 'name': project['name'], 'title': project_title(project['name']), 'date': project['date'],
                 'cloud_key': project.get('projectKey'), 'open_url': reverse('open_cloud_project', args=[project['id']]),
                 'delete_url': reverse('delete_cloud_project', args=[project['id']]),
                 'can_delete': can_delete}
                for project in list_cloud_projects() if can_open_cloud(request.user, project)
            ],
            'can_delete_plans': can_delete,
        })
    except (CloudUnavailable, OSError) as exc:
        return error_response(exc, status=503)


def can_open_cloud(user, project):
    from .authorization import application_profile, roles_for, has_role_configuration
    if application_profile(user) is not None:
        return True
    if is_administrator(user):
        return True
    roles = roles_for(user)
    if not has_role_configuration(user) or roles.filter(can_view=True, all_plans=True).exists():
        return True
    from django.db.models import Q
    copies = PdfPlan.objects.filter(Q(cloud_origin=project['id']) | Q(cloud_key=project.get('projectKey')))
    return any(can_access_plan(user, plan) for plan in copies)


@require_POST
@api_permissions()
def open_cloud_project(request, pdf_id):
    from .cloud_projects import CloudUnavailable, open_cloud_project as restore, list_cloud_projects

    started = perf_counter()
    try:
        from .authorization import application_profile, roles_for, has_role_configuration
        roles = roles_for(request.user)
        if application_profile(request.user) is None and has_role_configuration(request.user) and not is_administrator(request.user) and not roles.filter(can_view=True, all_plans=True).exists():
            project = next((p for p in list_cloud_projects() if p['id'] == pdf_id), None)
            if not project or not can_open_cloud(request.user, project):
                return error_response('Su rol no permite abrir este plano de la nube.', 403)
        cached = next((p for p in PdfPlan.objects.filter(cloud_origin=pdf_id, draft_of__isnull=True)
                       if can_access_plan(request.user, p)), None)
        if cached and cached.auto_save:
            plan, warning = cached, ''
        elif cached:
            plan, warning = restore(pdf_id, request.user, replace_plan=cached)
        else:
            plan, warning = restore(pdf_id, request.user)
        if not can_access_plan(request.user, plan):
            return error_response('Su rol no permite abrir este plano.', 403)
        response = JsonResponse({'plan': pdf_data(plan), 'warning': warning})
        response['Server-Timing'] = f'cloud-open;dur={(perf_counter() - started) * 1000:.1f}'
        return response
    except (CloudUnavailable, OSError) as exc:
        return error_response(exc, status=503)
    except ValidationError as exc:
        return error_response(exc)


@require_POST
@api_permissions()
def delete_cloud_project(request, pdf_id):
    from .cloud_projects import CloudUnavailable, drive_command, list_cloud_projects, project_title, supabase_query

    if not user_can_delete_plans(request.user):
        return error_response('Solo el administrador principal o los usuarios autorizados pueden eliminar planos.', status=403)

    try:
        project = next((item for item in list_cloud_projects() if item['id'] == pdf_id), None)
        if not project:
            return error_response('El proyecto ya no está en la nube.', status=404)
        excel_id = project['excelId']
        if not all(value and all(char.isascii() and (char.isalnum() or char in '_-') for char in value) for value in (pdf_id, excel_id)):
            return error_response('El identificador del archivo en la nube no es válido.')
        project_key = project.get('projectKey') or ''
        safe_key = project_key.replace("'", "''")
        assoc_filter = f" OR association_key = '{safe_key}'" if project_key else ''
        mobile_delete_sql = (
            "DO $$ BEGIN "
            "IF to_regclass('app_mobile.projects') IS NOT NULL THEN "
            f"DELETE FROM app_mobile.projects WHERE project_key = '{safe_key}'; "
            "END IF; "
            "IF to_regclass('app_mobile.operations') IS NOT NULL THEN "
            f"DELETE FROM app_mobile.operations WHERE entity = '{safe_key}'; "
            "END IF; "
            "END $$; "
        ) if project_key else ''
        supabase_query(
            f"BEGIN; "
            f"DELETE FROM public.saved_projects WHERE pdf_drive_file_id = '{pdf_id}'{assoc_filter}; "
            f"DELETE FROM public.pdf_plans WHERE drive_file_id = '{pdf_id}'{assoc_filter}; "
            f"DELETE FROM public.workbook_documents WHERE drive_file_id = '{excel_id}'{assoc_filter}; "
            f"{mobile_delete_sql}COMMIT;",
            read_only=False,
        )
        drive_command('--delete-project', '--drive-id', pdf_id, '--excel-id', excel_id)
    except (CloudUnavailable, OSError) as exc:
        return error_response(exc, status=503)
    with transaction.atomic():
        from django.db.models import Q
        copies = list(PdfPlan.objects.filter(cloud_origin=pdf_id, draft_of__isnull=True))
        if project_key:
            copies.extend(
                PdfPlan.objects.filter(
                    cloud_key=project_key, draft_of__isnull=True,
                ).filter(Q(cloud_origin='') | Q(cloud_origin=pdf_id))
            )
        unique_copies = {plan.pk: plan for plan in copies}
        removed = permanently_delete_plan_records(
            unique_copies.values(),
            keep_cloud=True,
            extra_cloud_keys=(project_key,) if project_key else (),
            extra_cloud_origins=(pdf_id,) if pdf_id else (),
            extra_plan_names=(project.get('name', '').strip(),) if isinstance(project.get('name'), str) and project.get('name').strip() else (),
        )
    return JsonResponse({'deleted': True, 'local_ids': removed})


@require_POST
@api_permissions(allow_add=True)
def save_project(request, kind, plan_id):
    from .authorization import plan_edit_level
    from .cloud_projects import CloudUnavailable

    started = perf_counter()
    permission = 'can_save_pdf_plan' if kind == 'pdf' else 'can_save_plan'
    if not capabilities(request.user)[permission]:
        return error_response('No tiene permiso para guardar planos.', status=403)
    plan = get_plan(kind, plan_id)
    working = plan if plan.draft_of_id else None
    offline_sync = False
    if request.body:
        try:
            offline_sync = bool(json_body(request).get('offline_sync'))
        except ValidationError:
            offline_sync = False
    try:
        with transaction.atomic():
            if not working:
                plan = get_object_or_404(type(plan).objects.select_for_update(), pk=plan.pk)
                if plan_edit_level(request.user, plan) not in ('add', 'full'):
                    return error_response('Abre el plano en edición para guardar los cambios permitidos.', 403)
            sync_token = request.headers.get('X-Project-Sync-Token')
            if sync_token is not None:
                receipt, created = project_sync_receipt(request.user, sync_token)
                if not created:
                    return sync_response(receipt)
            if working:
                working = get_object_or_404(type(working).objects.select_for_update(), pk=working.pk)
                from .plan_drafts import publish_draft
                plan = publish_draft(working, request.user)
            saved, layout_changed = persist_project(kind, plan, request.user, check_conflict=bool(working is not None or offline_sync))
            from django.db.models import F
            from .models import LivePlanState
            live_target = {'pdf_plan_id' if kind == 'pdf' else 'cad_plan_id': plan.pk}
            if working is not None or layout_changed:
                LivePlanState.objects.filter(**live_target).update(
                    revision=F('revision') + 1,
                )
            LivePlanState.objects.filter(**live_target).update(
                archived_revision=F('revision'),
            )
            if working:
                from .plan_drafts import copy_document, copy_markers
                documents = {}
                working.workbook = copy_document(plan.workbook, documents)
                working.listing = copy_document(plan.listing, documents)
                for field in ('name', 'sectors', 'display_settings'):
                    setattr(working, field, getattr(plan, field))
                inverse = {str(original): int(draft) for draft, original in working.draft_markers.items()}
                mapping = copy_markers(plan, working, documents, inverse)
                working.draft_markers = {str(draft): int(original) for original, draft in mapping.items()}
                working.draft_version = saved.saved_at.isoformat()
                working.draft_dirty = False
                working.save(update_fields=['workbook', 'listing', 'name', 'sectors', 'display_settings', 'draft_markers', 'draft_version', 'draft_dirty'])
            if sync_token is not None:
                record_project_sync(receipt, kind, plan)
    except (CloudUnavailable, OSError) as exc:
        return error_response(exc, status=503 if request.headers.get('X-Project-Sync-Token') else 400)
    except ValidationError as exc:
        return error_response(exc, status=409 if getattr(exc, 'code', '') == 'draft_conflict' else 400)
    saved.refresh_from_db(fields=['cloud_status', 'cloud_error', 'cloud_stage', 'cloud_progress'])
    result = {'saved': saved_data(saved, request.user), 'saved_at': saved.saved_at.isoformat()}
    if sync_token is not None:
        result.update(kind=kind, plan_id=plan.pk)
    if layout_changed or working:
        from .views import plan_data
        shown = working or plan
        result['plan'] = pdf_data(shown) if kind == 'pdf' else plan_data(shown, detail=True)
    # Offline storage receives the actual published object, never the working
    # copy that will immediately accept new (unsaved) buttons and workbook edits.
    if working:
        result['published_plan'] = pdf_data(plan) if kind == 'pdf' else plan_data(plan, detail=True)
    response = JsonResponse(result)
    response['Server-Timing'] = f'save-prepare;dur={(perf_counter() - started) * 1000:.1f}'
    return response


def persist_project(kind, plan, user, *, check_conflict=False, live=False):
    from django.conf import settings
    from .cloud_save import merge_only_additions, remote_changed_since_base
    from .plan_workbook import materialize_button_sources, organize_project_sheets
    from .terminal_monitor import is_monitor_enabled, queue_saved_project_sync

    layout_changed = materialize_button_sources(plan, user)
    if not live:
        layout_changed = organize_project_sheets(plan, user) or layout_changed
    if kind == 'pdf' and getattr(settings, 'PLANOS_ANDROID', False):
        import hashlib
        import json
        from .file_content import write_content
        from .project_service import build_project_manifest

        manifest, document, _ = build_project_manifest(plan)
        manifest_bytes = json.dumps(manifest, ensure_ascii=False).encode('utf-8')
        manifest_ref = write_content(manifest_bytes, 'json')
        workbook_ref = document.__dict__.get('content') or ''
        if not isinstance(workbook_ref, str) or not workbook_ref:
            workbook_ref = write_content(bytes(document.content), 'xlsx')
        wb_stem = Path(workbook_ref).stem.lower()
        wb_sha256 = wb_stem if len(wb_stem) == 64 else hashlib.sha256(bytes(document.content)).hexdigest()
        saved = SavedProject.objects.filter(pdf_plan=plan).first() or SavedProject(pdf_plan=plan)
        saved.name = plan.name
        saved.content = ''
        saved.saved_by = user
        saved._live_snapshot = {
            'snapshot_format': 'manifest_v1',
            'manifest_ref': manifest_ref,
            'workbook_ref': workbook_ref,
            'workbook_sha256': wb_sha256,
            'workbook_id': document.pk,
            'workbook_revision': document.revision,
            'source_name': plan.source.name if plan.source else '',
            'source_size': int(plan.size or 0),
            'pages': list(plan.pages or []),
        }
        saved.save()
        queue_saved_project_sync(kind, plan, b'', saved.saved_at, content_reference='')
        return saved, layout_changed
    content = export_project(kind, plan)
    if not live and kind == 'pdf' and is_monitor_enabled():
        if merge_only_additions(plan, user, content):
            layout_changed = True
            content = export_project(kind, plan)
        elif check_conflict and remote_changed_since_base(plan, content):
            raise ValidationError(
                'Otro usuario guardó cambios más recientes en la nube para este plano. Revisa o exporta tu borrador antes de continuar para no perder el trabajo del otro usuario.',
                code='draft_conflict',
            )
    saved, _ = SavedProject.objects.update_or_create(
        **{'pdf_plan' if kind == 'pdf' else 'cad_plan': plan},
        defaults={'name': plan.name, 'content': content, 'saved_by': user},
    )
    queue_saved_project_sync(kind, plan, content, saved.saved_at,
                             content_reference=saved.__dict__['content'])
    return saved, layout_changed


def project_sync_receipt(user, token):
    try:
        token = UUID(str(token))
    except ValueError as exc:
        raise ValidationError('El identificador de sincronización no es válido.') from exc
    return ProjectSyncReceipt.objects.get_or_create(user=user, token=token)


def sync_response(receipt):
    return JsonResponse({'kind': receipt.kind, 'plan_id': receipt.plan_id})


def record_project_sync(receipt, kind, plan):
    receipt.kind, receipt.plan_id = kind, plan.pk
    receipt.save(update_fields=['kind', 'plan_id'])


@require_POST
@api_permissions()
def sync_new_project(request):
    from .cloud_projects import CloudUnavailable
    from .project_service import create_offline_pdf

    if not capabilities(request.user)['can_save_pdf_plan']:
        return error_response('No tiene permiso para guardar planos.', status=403)
    try:
        with transaction.atomic():
            receipt, created = project_sync_receipt(request.user, request.POST.get('sync_token'))
            if not created:
                return sync_response(receipt)
            upload = request.FILES.get('file')
            if upload is None:
                raise ValidationError('Falta el archivo del plano guardado en el dispositivo.')
            if request.POST.get('format') == 'pdf':
                kind = 'pdf'
                plan = create_offline_pdf(upload, request.user, request.POST.get('draft', '{}'), request.FILES)
            else:
                kind, plan = import_project(upload, request.user)
            if not plan.auto_save:
                plan.auto_save = True
                plan.save(update_fields=['auto_save'])
            from .models import LivePlanState
            LivePlanState.objects.get_or_create(
                **({'pdf_plan': plan} if kind == 'pdf' else {'cad_plan': plan}),
                defaults={'revision': 1, 'archived_revision': 1},
            )
            persist_project(kind, plan, request.user)
            if kind == 'pdf':
                from .maintenance_reports import refresh_button_inboxes
                for marker in plan.markers.exclude(maintenance_key__isnull=True):
                    refresh_button_inboxes(marker)
            record_project_sync(receipt, kind, plan)
            return sync_response(receipt)
    except (CloudUnavailable, OSError) as exc:
        return error_response(exc, status=503)
    except ValidationError as exc:
        return error_response(exc)


def project_file(content, name):
    return FileResponse(BytesIO(content), as_attachment=True, filename=Path(name).stem + '.planproj', content_type='application/zip')


@require_GET
@api_permissions()
def download_project(request, kind, plan_id):
    from .file_content import write_content

    plan = get_plan(kind, plan_id)
    try:
        from .plan_workbook import markers as plan_markers, materialize_button_sources
        if plan_markers(plan).filter(source_workbook__isnull=False).exists():
            with transaction.atomic():
                materialize_button_sources(plan, request.user)
        archive = export_project(kind, plan)
        if not getattr(plan, 'draft_of_id', None):
            target = {'pdf_plan' if kind == 'pdf' else 'cad_plan': plan.pk}
            SavedProject.objects.filter(**target).update(
                name=plan.name,
                content=write_content(archive, 'planproj'),
            )
        return project_file(archive, plan.name)
    except (ValidationError, OSError) as exc:
        return error_response(exc)


@require_GET
@api_permissions()
def download_saved_project(request, saved_id):
    from .file_content import write_content

    saved = get_object_or_404(SavedProject.objects.select_related('cad_plan', 'pdf_plan'), pk=saved_id)
    plan = saved.pdf_plan if saved.pdf_plan_id else saved.cad_plan
    if not can_access_plan(request.user, plan) or not can_access_plan(request.user, plan, 'can_export'):
        return error_response('Su rol no permite exportar este plano.', 403)
    try:
        kind = 'pdf' if saved.pdf_plan_id else 'dxf'
        from .plan_workbook import markers as plan_markers, materialize_button_sources
        if plan_markers(plan).filter(source_workbook__isnull=False).exists():
            with transaction.atomic():
                materialize_button_sources(plan, request.user)
        archive = export_project(kind, plan)
        SavedProject.objects.filter(pk=saved.pk).update(
            name=plan.name,
            content=write_content(archive, 'planproj'),
        )
        return project_file(archive, plan.name)
    except (ValidationError, OSError) as exc:
        return error_response(exc)


@require_POST
@api_permissions()
def upload_project(request):
    upload = request.FILES.get('file')
    if upload is None:
        return error_response('Seleccione un archivo de proyecto .planproj.')
    publish = capabilities(request.user)['can_save_pdf_plan']
    plan = None
    try:
        from .cloud_projects import CloudUnavailable
        from .models import LivePlanState
        with transaction.atomic():
            kind, plan = import_project(upload, request.user)
            if not plan.auto_save:
                plan.auto_save = True
                plan.save(update_fields=['auto_save'])
            LivePlanState.objects.get_or_create(
                **({'pdf_plan': plan} if kind == 'pdf' else {'cad_plan': plan}),
                defaults={'revision': 1, 'archived_revision': 1},
            )
            if publish:
                persist_project(kind, plan, request.user, live=True)
                if kind == 'pdf':
                    from .maintenance_reports import refresh_button_inboxes
                    for marker in plan.markers.exclude(maintenance_key__isnull=True):
                        refresh_button_inboxes(marker)
    except (CloudUnavailable, OSError):
        if plan is not None and plan.source:
            try:
                plan.source.delete(save=False)
            except Exception:
                pass
        return error_response('No se pudo almacenar el proyecto en este momento. Intente nuevamente.', status=503)
    except ValidationError as exc:
        if plan is not None and plan.source:
            try:
                plan.source.delete(save=False)
            except Exception:
                pass
        return error_response(exc)
    from .views import plan_data
    return JsonResponse({'kind': kind, 'plan': pdf_data(plan) if kind == 'pdf' else plan_data(plan, detail=True)}, status=201)


def listing_template(count):
    source = (Path(__file__).resolve().parent / 'data' / 'motor-list-template.xlsx').read_bytes()
    if count <= 9:
        return source
    workbook = load_workbook(BytesIO(source))
    try:
        sheet = workbook['Listado']
        row_merges = [(item.min_col, item.max_col) for item in sheet.merged_cells.ranges if item.min_row == 16 and item.max_row == 16]
        for number in range(10, min(count, 5000) + 1):
            row = 7 + number
            for column in range(2, sheet.max_column + 1):
                cell = sheet.cell(row, column)
                cell._style = copy(sheet.cell(16, column)._style)
            for first, last in row_merges:
                sheet.merge_cells(start_row=row, start_column=first, end_row=row, end_column=last)
            sheet.cell(row, 2, number)
            sheet.row_dimensions[row].height = sheet.row_dimensions[16].height
        output = BytesIO()
        workbook.save(output)
        return output.getvalue()
    finally:
        workbook.close()


@require_POST
@api_permissions()
def assign_plan_listing(request, kind, plan_id):
    plan = get_plan(kind, plan_id)
    from .plan_workbook import add_listing, add_existing_listing, change_primary_listing, rename_listing, delete_listing, workspace_data, WorkbookConflict
    try:
        upload = request.FILES.get('file')
        if upload is not None:
            if request.POST.get('action') == 'inspect':
                from .button_import import inspect_button_file
                return JsonResponse(inspect_button_file(upload, request.POST.get('source_sheet'), preview=True))
            add_listing(plan, request.user, upload, request.POST.get('source_sheet'))
        else:
            data = json_body(request)
            if data.get('action') == 'delete':
                delete_listing(plan, positive_integer(data.get('listing_id'), 'Listado'), request.user)
            elif data.get('action') == 'rename':
                rename_listing(plan, positive_integer(data.get('listing_id'), 'Listado'), data.get('name'), request.user)
            elif data.get('action') == 'set_primary':
                change_primary_listing(plan, data.get('sheet'), request.user)
            elif data.get('action') == 'add_sheet':
                add_existing_listing(plan, data.get('sheet'), request.user)
            elif data.get('action') == 'add' or data.get('create_template') is True:
                add_listing(plan, request.user)
            else:
                raise ValidationError('Elija una hoja o agregue un nuevo listado.')
    except PermissionError as exc:
        return error_response(exc, status=403)
    except ValidationError as exc:
        return error_response(exc, status=409 if isinstance(exc, WorkbookConflict) else 400)
    except OSError:
        return unavailable_workbook()
    return JsonResponse(workspace_data(plan, request.user))


@api_permissions()
def plan_workbook(request, kind, plan_id):
    from .plan_workbook import empty_workbook, ensure_workbook, import_workbook, initialize_marker, markers, workspace_data, WorkbookConflict
    from .views import validate_excel, plan_data
    if request.method not in ('GET', 'POST'):
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(['GET', 'POST'])
    plan = get_plan(kind, plan_id)
    try:
        document = ensure_workbook(plan, request.user)
        if request.method == 'POST':
            upload = request.FILES.get('file')
            if upload is not None:
                validate_excel(upload)
                from .workbook_service import sanitize_col_level
                import_workbook(plan, upload.name, sanitize_col_level(upload.read()), request.user,
                                first_as_listing=request.POST.get('first_as_listing') == 'true')
            elif json_body(request).get('action') == 'template':
                if document.plan_mode != 'template':
                    import_workbook(plan, 'Excel del plano.xlsx', empty_workbook(), request.user)
                    document.refresh_from_db()
                    document.plan_mode = 'template'
                    document.save(update_fields=['plan_mode'])
                for marker in markers(plan).filter(sheet_name=''):
                    initialize_marker(marker, request.user)
            else:
                raise ValidationError('Seleccione un Excel o el formato vacío.')
        result = workspace_data(plan, request.user)
        if request.method == 'POST':
            result['plan'] = pdf_data(plan) if kind == 'pdf' else plan_data(plan, detail=True)
        return JsonResponse(result)
    except ValidationError as exc:
        return error_response(exc, status=409 if isinstance(exc, WorkbookConflict) else 400)
    except OSError:
        return unavailable_workbook()


@require_GET
@api_permissions()
def workbook_csv(request, workbook_id):
    from .workbook_service import load_document
    document = get_object_or_404(WorkbookDocument, pk=workbook_id)
    try:
        workbook = load_document(document.content, read_only=False, data_only=True)
    except OSError:
        return unavailable_workbook()
    except ValidationError as exc:
        return error_response(exc)
    try:
        name = request.GET.get('sheet') or workbook.sheetnames[0]
        if name not in workbook.sheetnames:
            return error_response('La hoja solicitada no existe.')
        sheet = workbook[name]
        used = [cell for cell in sheet._cells.values() if cell.value is not None]
        rows = max((cell.row for cell in used), default=1)
        cols = max((cell.column for cell in used), default=1)
        if rows * cols > 5_000_000:
            return error_response('La hoja es demasiado grande para exportarla a CSV. Exporte el libro como XLSX.')
        stream = StringIO(newline='')
        writer = csv.writer(stream)
        for row in sheet.iter_rows(max_row=rows, max_col=cols):
            values = []
            for cell in row:
                value = '' if cell.value is None else formatted_value(cell.value, cell.number_format, workbook.epoch)
                # CSV has no cell types. Keep user text from becoming a formula
                # when a spreadsheet application opens the exported file.
                if isinstance(cell.value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
                    value = "'" + value
                values.append(value)
            writer.writerow(values)
        return FileResponse(BytesIO(stream.getvalue().encode('utf-8-sig')), as_attachment=True, filename=f'{Path(document.name).stem}-{name}.csv', content_type='text/csv; charset=utf-8')
    finally:
        workbook.close()


@require_GET
@api_permissions()
def project_version(request, kind, plan_id):
    from django.db.models import F
    from .cloud_projects import CloudUnavailable, cloud_project_reference, drive_pair_matches
    from .live_plans import revision_token, target as live_target
    from .models import LivePlanState
    plan = get_plan(kind, plan_id)
    if plan.draft_of_id:
        plan = plan.draft_of
    target = {'pdf_plan_id' if kind == 'pdf' else 'cad_plan_id': plan.pk}
    saved = SavedProject.objects.filter(**target).values('saved_at', 'cloud_status').first()
    current = saved['saved_at'].isoformat() if saved and saved['saved_at'] else ''
    known = request.GET.get('version', current)
    stale = bool(known and current and known != current)
    pending_upload = (
        bool(saved and saved['cloud_status'] in ('pending', 'uploaded', 'partial'))
        or LivePlanState.objects.filter(**live_target(plan), revision__gt=F('archived_revision')).exists()
    )
    result = {'stale': stale, 'remote': False, 'latest_version': current,
              'live_revision': revision_token(request.user, plan),
              'auto_save': bool(plan.auto_save),
              'refresh_url': reverse('refresh_project', args=[kind, plan.pk]), 'verified': True}
    if plan.auto_save and hasattr(plan, 'live_state'):
        return JsonResponse(result)
    if kind == 'pdf' and plan.cloud_origin and plan.cloud_workbook_version and not pending_upload:
        try:
            remote = cloud_project_reference(plan.cloud_origin)
            if remote and remote.get('excelId'):
                result['remote'] = not drive_pair_matches(plan, remote)
                result['stale'] = stale or result['remote']
            else:
                result.update(verified=False, warning='El par PDF y Excel no está disponible en la nube. Se conserva la copia descargada.')
        except CloudUnavailable:
            result.update(verified=False, warning='No se pudo comprobar la versión en la nube. Se conserva la última copia descargada.')
    return JsonResponse(result)


@require_POST
@api_permissions()
def refresh_project(request, kind, plan_id):
    from .cloud_projects import CloudUnavailable, cloud_project_reference, drive_pair_matches, open_cloud_project as restore
    from .models import LivePlanState
    from .views import plan_data
    plan = get_plan(kind, plan_id)
    if plan.draft_of_id:
        plan = plan.draft_of
    try:
        warning = ''
        restored = False
        if kind == 'pdf' and plan.cloud_origin:
            saved = SavedProject.objects.filter(pdf_plan_id=plan.pk).values('cloud_status').first()
            if saved and saved['cloud_status'] in ('pending', 'uploaded', 'partial'):
                return JsonResponse({'plan': pdf_data(plan), 'warning': ''})
            if plan.cloud_workbook_version:
                remote = cloud_project_reference(plan.cloud_origin)
                if remote and remote.get('excelId') and drive_pair_matches(plan, remote):
                    return JsonResponse({'plan': pdf_data(plan), 'warning': ''})
            plan, warning = restore(plan.cloud_origin, request.user, replace_plan=plan)
            restored = True
        if not plan.auto_save:
            plan.auto_save = True
            plan.save(update_fields=['auto_save'])
        target = {'pdf_plan': plan} if kind == 'pdf' else {'cad_plan': plan}
        state, _ = LivePlanState.objects.get_or_create(**target, defaults={'revision': 1, 'archived_revision': 1})
        if restored:
            next_rev = state.revision + 1
            LivePlanState.objects.filter(pk=state.pk).update(revision=next_rev, archived_revision=next_rev, editor=request.user)
        return JsonResponse({'plan': pdf_data(plan) if kind == 'pdf' else plan_data(plan, detail=True), 'warning': warning})
    except (CloudUnavailable, OSError) as exc:
        return error_response(exc, 503)
    except ValidationError as exc:
        return error_response(exc)
