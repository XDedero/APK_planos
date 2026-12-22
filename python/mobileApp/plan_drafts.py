"""Private working copies; publishing remains an explicit Guardar plano action."""
from copy import copy, deepcopy
from xml.etree import ElementTree

from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404

from .models import LatestMaintenance, Motor, PdfMarker, PdfPlan, Plan, PlanWorkbookSheet, SavedProject, WorkbookDocument

PERMISSION_CHANGED = 'permission_changed'


def lock_plan_for_button_creation(queryset, plan_id):
    parent_id = get_object_or_404(queryset.values_list('draft_of_id', flat=True), pk=plan_id)
    original = get_object_or_404(queryset.select_for_update(), pk=parent_id or plan_id)
    if not parent_id:
        return original
    draft = get_object_or_404(queryset.select_for_update(), pk=plan_id)
    draft.draft_of = original
    return draft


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
    locked = WorkbookDocument.objects.select_for_update().filter(pk=document.pk).first()
    if locked is None:
        return None
    values = {}
    for field in WorkbookDocument._meta.concrete_fields:
        if field.primary_key or field.name == 'updated_at':
            continue
        if field.name == 'content':
            values[field.attname] = (locked.__dict__['content'] if 'content' in locked.__dict__ else
                                    WorkbookDocument.objects.filter(pk=locked.pk).values_list('content', flat=True).get())
        else:
            values[field.attname] = deepcopy(getattr(locked, field.attname))
    clone = WorkbookDocument.objects.create(**values)
    memo[document.pk] = clone
    sheets = []
    for sheet in locked.plan_sheets.all():
        data = {f.attname: deepcopy(getattr(sheet, f.attname)) for f in sheet._meta.concrete_fields
                if not f.primary_key and f.name != 'workbook'}
        sheets.append(PlanWorkbookSheet(workbook=clone, **data))
    PlanWorkbookSheet.objects.bulk_create(sheets)
    return clone


def copy_markers(source, destination, documents, previous=None, *, additions=None):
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
    if additions is not None:
        result.update(previous)
        retained.extend(existing)
    source_buttons = additions if additions is not None else getattr(source, related).select_related('workbook', 'source_workbook')
    for marker in source_buttons:
        values = {f.attname: deepcopy(getattr(marker, f.attname)) for f in model._meta.concrete_fields
                  if not f.primary_key and f.name not in ('plan', 'workbook', 'source_workbook')}
        values['workbook'] = copy_document(marker.workbook, documents)
        if values['workbook'] is None and marker.sheet_name and not marker.source_workbook_id and getattr(destination, 'workbook_id', None):
            values['workbook'] = destination.workbook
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


def publish_sector_additions(draft, original, additions, user):
    from .plan_workbook import _append, ensure_workbook

    documents = {}
    if draft.workbook_id and additions:
        workbook = ensure_workbook(original, user)
        documents[draft.workbook_id] = workbook
        existing_sheets = set(workbook.plan_sheets.values_list('name', flat=True))
        added_sheets = {}
        for button in additions:
            name = button.sheet_name
            if button.workbook_id != draft.workbook_id or not name or name in existing_sheets:
                continue
            if name not in added_sheets:
                sheet = draft.workbook.plan_sheets.get(name=name, is_listing=False)
                added_sheets[name] = _append(workbook, draft.workbook.content, name, user,
                                             origin=sheet.origin_uuid, deduplicate=False).name
            button.sheet_name = added_sheets[name]
            if isinstance(button, Motor):
                button.excel_sheets = [button.sheet_name]
    return copy_markers(draft, original, documents, draft.draft_markers, additions=additions)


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
    excluded = {'id', 'auto_save', 'cloud_key', 'cloud_snapshot', 'imported_at', 'workbook', 'listing',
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
    from .authorization import plan_edit_grant
    from .models import PlanEditGrant

    original = type(draft).objects.select_for_update().get(pk=draft.draft_of_id)
    level, allowed_sector = plan_edit_grant(user, original)
    if draft.draft_user_id != user.pk or level not in ('add', 'sector', 'full'):
        raise ValidationError('El permiso de edición de este plano ya no está disponible.')
    draft.refresh_from_db(from_queryset=type(draft).objects.select_for_update())
    if draft.draft_version == PERMISSION_CHANGED:
        raise ValidationError('Tu permiso sobre este plano cambió. Reabre el plano para trabajar con el permiso actual.', code='draft_conflict')
    if saved_version(original) != draft.draft_version:
        raise ValidationError('Otro usuario guardó una versión más reciente. Reabra el plano antes de guardar; su borrador se conserva.', code='draft_conflict')
    if level == 'sector':
        from .sectors import validate_button_sector

        if draft.name != original.name or draft.sectors != original.sectors or draft.display_settings != original.display_settings:
            raise ValidationError('Tu permiso no permite modificar los sectores ni la estructura del plano.')
        related = 'motors' if isinstance(original, Plan) else 'markers'
        existing_ids = set(getattr(original, related).values_list('pk', flat=True))
        mapped_ids = {pk for pk in (draft.draft_markers or {}).values() if pk is not None}
        if mapped_ids != existing_ids:
            raise ValidationError('Tu permiso no permite eliminar botones existentes del plano.')
        additions = list(getattr(draft, related).exclude(pk__in=draft.draft_markers).select_related('workbook', 'source_workbook'))
        view_box = tuple(map(float, ElementTree.fromstring(original.svg).attrib['viewBox'].split())) if related == 'motors' else None
        for button in additions:
            if button.sector_id != allowed_sector:
                raise ValidationError('Solo puedes guardar botones nuevos dentro del sector autorizado.')
            if related == 'motors':
                validate_button_sector(original, allowed_sector, 1, (button.svg_x, button.svg_y), view_box=view_box)
            else:
                validate_button_sector(original, allowed_sector, button.page, (button.x, button.y))
    validate_maintenance_assignments(draft, original)
    if level == 'sector':
        draft.draft_markers = publish_sector_additions(draft, original, additions, user)
        return original
    documents = {}
    for field in ('name', 'sectors', 'display_settings'):
        setattr(original, field, deepcopy(getattr(draft, field)))
    original.workbook = copy_document(draft.workbook, documents)
    original.listing = copy_document(draft.listing, documents)
    original.save(update_fields=['name', 'sectors', 'display_settings', 'workbook', 'listing'])
    valid_sectors = {row['id'] for row in (original.sectors or []) if isinstance(row, dict) and 'id' in row}
    stale_grants = PlanEditGrant.objects.filter(
        cloud_key=original.cloud_key, level=PlanEditGrant.Level.SECTOR,
    ).exclude(sector_id__in=valid_sectors)
    revoked = list(stale_grants.values_list('user_id', flat=True))
    if revoked:
        original.drafts.filter(draft_user_id__in=revoked).exclude(pk=draft.pk).update(draft_version=PERMISSION_CHANGED)
    draft.draft_markers = copy_markers(draft, original, documents, draft.draft_markers)
    return original
