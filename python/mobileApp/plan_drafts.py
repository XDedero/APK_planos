"""Private working copies; publishing remains an explicit Guardar plano action."""
from copy import copy, deepcopy

from django.core.exceptions import ValidationError
from django.db import transaction

from .models import LatestMaintenance, Motor, PdfMarker, PdfPlan, Plan, PlanWorkbookSheet, SavedProject, WorkbookDocument

PERMISSION_CHANGED = 'permission_changed'


def saved_version(plan):
    target = {'cad_plan_id' if isinstance(plan, Plan) else 'pdf_plan_id': plan.pk}
    stamp = SavedProject.objects.filter(**target).values_list('saved_at', flat=True).first()
    return stamp.isoformat() if stamp else ''


def offline_draft_for(user, data, *, plan=None, document=None):
    """Recheck the private target before replaying a persisted device change."""
    from .authorization import can_edit_plan
    from .project_service import plan_model

    def conflict():
        return ValidationError('El borrador cambió o ya no está disponible. El cambio se conserva en el dispositivo.',
                               code='draft_conflict')

    if not isinstance(data, dict) or type(data.get('id')) is not int or not isinstance(data.get('version'), str):
        raise conflict()
    model = plan_model(data.get('kind'))
    if plan is None:
        plan = model.objects.select_for_update().filter(pk=data['id']).first()
    if (not isinstance(plan, model) or plan.pk != data['id'] or not plan.draft_of_id or
            plan.draft_user_id != user.pk or plan.draft_version != data['version'] or not can_edit_plan(user, plan)):
        raise conflict()
    if document is not None and document.pk not in (plan.workbook_id, plan.listing_id):
        buttons = plan.markers if isinstance(plan, PdfPlan) else plan.motors
        if not (buttons.filter(workbook=document).exists() or buttons.filter(source_workbook=document).exists()):
            raise conflict()
    return plan


def copy_document(document, memo):
    if not document:
        return None
    if document.pk in memo:
        return memo[document.pk]
    values = {}
    for field in WorkbookDocument._meta.concrete_fields:
        if field.primary_key or field.name == 'updated_at':
            continue
        if field.name == 'content':
            values[field.attname] = (document.__dict__['content'] if 'content' in document.__dict__ else
                                    WorkbookDocument.objects.filter(pk=document.pk).values_list('content', flat=True).get())
        else:
            values[field.attname] = deepcopy(getattr(document, field.attname))
    clone = WorkbookDocument.objects.create(**values)
    memo[document.pk] = clone
    sheets = []
    for sheet in document.plan_sheets.all():
        data = {f.attname: deepcopy(getattr(sheet, f.attname)) for f in sheet._meta.concrete_fields
                if not f.primary_key and f.name != 'workbook'}
        sheets.append(PlanWorkbookSheet(workbook=clone, **data))
    PlanWorkbookSheet.objects.bulk_create(sheets)
    return clone


def copy_markers(source, destination, documents, previous=None):
    from .maintenance import keep_approved_date
    from .maintenance_assignments import eligible_users
    from .maintenance_defects import notify_defects
    from .maintenance_reports import archive_deleted_button, refresh_button_inboxes

    model, related = (Motor, 'motors') if isinstance(source, Plan) else (PdfMarker, 'markers')
    result, retained, created, updated, pairs = {}, [], [], [], []
    publishing = source.draft_of_id == destination.pk
    targets = getattr(destination, related).all()
    if publishing:
        targets = targets.select_for_update()
    existing = {marker.pk: marker for marker in targets}
    maintenance_changes, defect_changes = [], []
    latest = LatestMaintenance.objects.in_bulk({marker.maintenance_key for marker in existing.values()
                                               if marker.maintenance_key}) if publishing else {}
    for marker in getattr(source, related).select_related('workbook', 'source_workbook'):
        values = {f.attname: deepcopy(getattr(marker, f.attname)) for f in model._meta.concrete_fields
                  if not f.primary_key and f.name not in ('plan', 'workbook', 'source_workbook')}
        values['workbook'] = copy_document(marker.workbook, documents)
        values['source_workbook'] = copy_document(marker.source_workbook, documents)
        original_id = (previous or {}).get(str(marker.pk))
        target = existing.get(original_id)
        if target:
            approved = latest.get(marker.maintenance_key)
            if approved:
                keep_approved_date(values, approved.performed_on)
            if publishing and any(getattr(target, field) != values[field] for field in (
                'maintenance_key', 'last_maintenance', 'next_maintenance',
                'maintenance_responsibles', 'maintenance_supervisors',
            )):
                maintenance_changes.append((target, copy(target)))
            if publishing and target.maintenance_defects != values['maintenance_defects']:
                defect_changes.append((target, target.maintenance_defects))
            for key, value in values.items():
                setattr(target, key, value)
            updated.append(target)
        else:
            target = model(plan=destination, **values)
            created.append(target)
            if publishing and target.maintenance_defects:
                defect_changes.append((target, []))
        pairs.append((marker.pk, target))
    model.objects.bulk_create(created, batch_size=200)
    if updated:
        model.objects.bulk_update(updated, [f.name for f in model._meta.concrete_fields if not f.primary_key and f.name != 'plan'], batch_size=100)
    for source_id, target in pairs:
        result[str(source_id)] = target.pk
        retained.append(target.pk)
    if publishing:
        for pk in existing.keys() - set(retained):
            archive_deleted_button(existing[pk])
        maintenance_changes.extend((button, None) for button in created if button.maintenance_key)
        if maintenance_changes:
            users = eligible_users()
            for button, before in maintenance_changes:
                refresh_button_inboxes(button, before, users=users)
        if defect_changes:
            notify_defects(defect_changes, source.draft_user)
    getattr(destination, related).exclude(pk__in=retained).delete()
    return result


def validate_maintenance_assignments(draft, original):
    related = 'motors' if isinstance(original, Plan) else 'markers'
    incomplete = list(getattr(draft, related).filter(
        category__maintenance_required=True, next_maintenance__isnull=True,
    ).values_list('pk', 'category_id'))
    original_ids = {draft.draft_markers.get(str(marker_id)) for marker_id, _ in incomplete} - {None}
    legacy = dict(getattr(original, related).filter(
        pk__in=original_ids, next_maintenance__isnull=True,
    ).values_list('pk', 'category_id'))
    # Existing assignments can be completed when their equipment details are known.
    if any(legacy.get(draft.draft_markers.get(str(marker_id))) != category_id for marker_id, category_id in incomplete):
        raise ValidationError('Completa la fecha y la frecuencia de mantención de los botones nuevos o reasignados.')


@transaction.atomic
def working_copy(original, user):
    from .authorization import can_edit_plan

    if original.draft_of_id:
        original = original.draft_of
    # Every opening gets a fresh editing session from the published drawing.
    # Never resume a previous session's unsaved buttons, even for the same user.
    original = type(original).objects.select_for_update().get(pk=original.pk)
    if not can_edit_plan(user, original):
        raise PermissionError('El permiso de edición de este plano ya no está disponible.')
    excluded = {'id', 'cloud_key', 'cloud_snapshot', 'imported_at', 'workbook', 'listing',
                'draft_of', 'draft_user', 'draft_version', 'draft_markers', 'draft_dirty'}
    values = {f.attname: deepcopy(getattr(original, f.attname)) for f in original._meta.concrete_fields
              if f.name not in excluded}
    documents = {}
    draft = type(original).objects.create(**values, draft_of=original, draft_user=user,
        draft_version=saved_version(original), workbook=copy_document(original.workbook, documents),
        listing=copy_document(original.listing, documents))
    mapping = copy_markers(original, draft, documents)
    draft.draft_markers = {str(new): int(old) for old, new in mapping.items()}
    draft.save(update_fields=['draft_markers'])
    return draft


def publish_draft(draft, user):
    """Called inside the save transaction. Recheck access and prevent lost saves."""
    from .authorization import can_edit_plan
    original = type(draft).objects.select_for_update().get(pk=draft.draft_of_id)
    if draft.draft_user_id != user.pk or not can_edit_plan(user, original):
        raise ValidationError('El permiso de edición de este plano ya no está disponible.')
    draft.refresh_from_db(from_queryset=type(draft).objects.select_for_update())
    if draft.draft_version == PERMISSION_CHANGED:
        raise ValidationError('Tu permiso sobre este plano cambió. Reabre el plano para trabajar con el permiso actual.', code='draft_conflict')
    if saved_version(original) != draft.draft_version:
        raise ValidationError('Otro usuario guardó una versión más reciente. Reabra el plano antes de guardar; su borrador se conserva.', code='draft_conflict')
    validate_maintenance_assignments(draft, original)
    documents = {}
    for field in ('name', 'sectors', 'display_settings'):
        setattr(original, field, deepcopy(getattr(draft, field)))
    original.workbook = copy_document(draft.workbook, documents)
    original.listing = copy_document(draft.listing, documents)
    original.save(update_fields=['name', 'sectors', 'display_settings', 'workbook', 'listing'])
    draft.draft_markers = copy_markers(draft, original, documents, draft.draft_markers)
    return original
