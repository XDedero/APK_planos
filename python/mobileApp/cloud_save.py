"""Track the last shared state and merge saves that only add new button sheets."""
from collections import OrderedDict
from copy import deepcopy
import hashlib
from io import BytesIO
import json
from pathlib import PurePosixPath
from threading import Lock
from xml.etree import ElementTree as ET
from zipfile import ZipFile

from django.core.exceptions import ValidationError

from .models import PdfMarker, PdfPlan, PlanWorkbookSheet, WorkbookDocument
from .project_service import open_plan_source
from .sectors import validate_button_sector
from .xlsx_package import S, append_sheet, arrange_sheets, package, relpath, resolve, sheet_names, write_sheet_origins


def _digest(value):
    return hashlib.sha256(value).hexdigest()


_SHEET_HASH_CACHE = OrderedDict()
_SHEET_HASH_LOCK = Lock()
_MAX_SHEET_HASH_CACHE = 512


def _sheet_hashes(content, rows):
    """Ignore automatic tab renames, ZIP timestamps and unused appended styles."""
    from .workbook_service import _sheet_paths

    aliases = {row.name: f'Sheet_{row.pk}' for row in rows}
    normalized = arrange_sheets(content, aliases, sheet_names(content))
    parts = package(normalized)
    with ZipFile(BytesIO(normalized)) as archive:
        paths = _sheet_paths(archive)
    styles = None
    formats = None
    styles_bytes = parts.get('xl/styles.xml', b'')
    styles_digest = _digest(styles_bytes)
    theme_bytes = parts.get('xl/theme/theme1.xml', b'')
    theme_digest = _digest(theme_bytes)
    strings_bytes = parts.get('xl/sharedStrings.xml', b'')
    strings_digest = _digest(strings_bytes)
    strings = None

    def serialized(node):
        return ET.canonicalize(ET.tostring(node, encoding='unicode')).encode()

    def graph(part, seen):
        if part in seen:
            return b''
        seen.add(part)
        data = parts[part]
        value = serialized(ET.fromstring(data)) if part.endswith('.xml') else data
        relationships = relpath(part)
        if relationships in parts:
            root = ET.fromstring(parts[relationships])
            value += serialized(root)
            for relation in root:
                if relation.get('TargetMode') != 'External':
                    target = resolve(part, relation.get('Target'))
                    if target in parts:
                        value += graph(target, seen)
        return value

    def safe_int(raw):
        try:
            return int(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None

    result = {}
    for row in rows:
        path = paths[aliases[row.name]]
        cache_key = None
        if relpath(path) not in parts:
            cache_key = (_digest(parts[path]), styles_digest, theme_digest, strings_digest)
            with _SHEET_HASH_LOCK:
                cached = _SHEET_HASH_CACHE.get(cache_key)
                if cached is not None:
                    _SHEET_HASH_CACHE.move_to_end(cache_key)
                    result[str(row.pk)] = cached
                    continue
        if styles is None:
            styles = ET.fromstring(styles_bytes) if styles_bytes else ET.Element('{' + S + '}styleSheet')
            format_nodes = styles.find('{' + S + '}numFmts')
            formats = {item.get('numFmtId'): item for item in (format_nodes if format_nodes is not None else [])}
        root = ET.fromstring(parts[path])
        value = graph(path, set()) + theme_bytes
        cell_xfs = styles.find('{' + S + '}cellXfs')
        indices = set()
        for node in root.iter():
            if node.tag.split('}')[-1] in ('c', 'row', 'col'):
                idx = safe_int(node.get('s', node.get('style', '0')))
                if idx is not None and idx >= 0:
                    indices.add(idx)
        for index in sorted(indices):
            if cell_xfs is None or index >= len(cell_xfs):
                continue
            xf = cell_xfs[index]
            value += serialized(xf)
            for attr, group in [('fontId', 'fonts'), ('fillId', 'fills'), ('borderId', 'borders'), ('xfId', 'cellStyleXfs')]:
                gid = safe_int(xf.get(attr))
                group_el = styles.find('{' + S + '}' + group)
                if gid is not None and group_el is not None and 0 <= gid < len(group_el):
                    value += serialized(group_el[gid])
            if xf.get('numFmtId') in formats:
                value += serialized(formats[xf.get('numFmtId')])
        dxfs = styles.find('{' + S + '}dxfs')
        for node in root.iter():
            dxf_id = safe_int(node.get('dxfId'))
            if dxf_id is not None and dxfs is not None and 0 <= dxf_id < len(dxfs):
                value += serialized(dxfs[dxf_id])
        if strings_bytes:
            if strings is None:
                strings = ET.fromstring(strings_bytes)
            for cell in root.findall('.//{' + S + '}c[@t="s"]'):
                v_node = cell.find('{' + S + '}v')
                s_idx = safe_int(v_node.text if v_node is not None else None)
                if s_idx is not None and 0 <= s_idx < len(strings):
                    value += serialized(strings[s_idx])
        digest_value = _digest(value)
        result[str(row.pk)] = digest_value
        if cache_key is not None:
            with _SHEET_HASH_LOCK:
                _SHEET_HASH_CACHE[cache_key] = digest_value
                if len(_SHEET_HASH_CACHE) > _MAX_SHEET_HASH_CACHE:
                    _SHEET_HASH_CACHE.popitem(last=False)
    return result


def _read_pdf_source(plan, archive=None, source=None):
    if source is not None:
        return source
    if archive is not None and 'plan/source.pdf' in archive.namelist():
        return archive.read('plan/source.pdf')
    with open_plan_source('pdf', plan) as stream:
        return stream.read()


def workbook_digest(document):
    """SHA-256 of the workbook without downloading it when its reference already carries the hash."""
    ref = document.__dict__.get('content')
    if isinstance(ref, str) and ref:
        stem = PurePosixPath(ref).stem
        if len(stem) == 64 and all(char in '0123456789abcdef' for char in stem):
            return stem
    return _digest(bytes(document.content))


def capture_base_state(plan, content=None, *, source=None, manifest=None, document=None, marker_pks=None, previous_base=None, include_sheet_hashes=True):
    """Describe the last shared state.

    Without ``content`` nothing is zipped: the manifest is read straight from the
    database and hashes already known in ``previous_base`` are reused when the
    PDF reference and the workbook bytes did not change.
    """
    from .plan_workbook import ensure_workbook
    from .project_service import build_project_manifest

    workbook = None
    if content is not None:
        with ZipFile(BytesIO(content)) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            workbook = archive.read('workbooks/w1.xlsx')
            if source is None and 'plan/source.pdf' in archive.namelist():
                source = archive.read('plan/source.pdf')
        marker_pks = None
        document = ensure_workbook(plan)
        workbook_sha256 = _digest(workbook)
    else:
        if manifest is None:
            manifest, document, rows = build_project_manifest(plan, document=document)
            marker_pks = [row.pk for row in rows]
        elif document is None:
            document = ensure_workbook(plan)
        workbook_sha256 = workbook_digest(document)
    if marker_pks is None:
        marker_pks = list(plan.markers.order_by('pk').values_list('pk', flat=True))
    previous = previous_base or {}
    source_name = plan.source.name if plan.source else ''
    if source is not None:
        source_hash = _digest(source)
    elif (previous.get('source') and source_name and previous.get('source_name') == source_name
          and previous.get('source_size') == plan.size):
        source_hash = previous['source']
    else:
        source_hash = _digest(_read_pdf_source(plan))
    rows = list(document.plan_sheets.all())
    by_name = {row.name: str(row.pk) for row in rows}
    used = {item['sheet'] for item in manifest['markers']}
    included = [row for row in rows if row.name != 'Sin fichas' or row.is_listing or row.name in used]
    names = [row.name for row in rows]
    known = previous.get('sheets') or {}
    if (previous.get('workbook_sha256') == workbook_sha256 and previous.get('sheet_names') == names
            and isinstance(known, dict)
            and all(str(row.pk) in known and isinstance(known[str(row.pk)], dict) and known[str(row.pk)].get('hash') for row in included)):
        hashes = {str(row.pk): known[str(row.pk)]['hash'] for row in included}
    elif not include_sheet_hashes:
        hashes = None
    else:
        if workbook is None:
            workbook = bytes(document.content)
        hashes = _sheet_hashes(workbook, rows)
    buttons = {}
    for pk, item in zip(marker_pks, manifest['markers']):
        item = dict(item)
        item.pop('workbook', None)
        item['sheet'] = by_name.get(item['sheet'])
        buttons[str(pk)] = item
    sheets_state = None if hashes is None else {str(row.pk): {
        'hash': hashes[str(row.pk)], 'listing': row.is_listing, 'primary': row.is_primary,
        'protected': row.is_protected, 'order': row.listing_order, 'origin': str(row.origin_uuid or ''),
    } for row in included}
    return {'name': manifest['name'], 'mode': manifest['workbook_mode'], 'source': source_hash, 'display': manifest.get('display_settings', {}), 'sectors': manifest.get('sectors', []),
            'source_name': source_name, 'source_size': plan.size, 'workbook_sha256': workbook_sha256, 'sheet_names': names,
            'buttons': buttons, 'sheets': sheets_state}


def build_sheets_state(workbook_bytes, rows, included_pks=None):
    hashes = _sheet_hashes(workbook_bytes, rows)
    included = [row for row in rows if included_pks is None or row.pk in included_pks]
    return {str(row.pk): {
        'hash': hashes[str(row.pk)], 'listing': row.is_listing, 'primary': row.is_primary,
        'protected': row.is_protected, 'order': row.listing_order, 'origin': str(row.origin_uuid or ''),
    } for row in included}


def added_buttons(base, current):
    if not base or not current or not isinstance(base.get('sheets'), dict) or not isinstance(current.get('sheets'), dict):
        return []
    if any(base.get(key, [] if key == 'sectors' else None) != current.get(key) for key in ('name', 'mode', 'source', 'sectors')):
        return []
    for group in ('buttons', 'sheets'):
        if any(current[group].get(key) != value for key, value in base[group].items()):
            return []
    additions = [key for key in current['buttons'] if key not in base['buttons']]
    extra_sheets = set(current['sheets']) - set(base['sheets'])
    if (not additions or not extra_sheets
            or any(current['buttons'][key]['sheet'] not in extra_sheets for key in additions)
            or extra_sheets != {current['buttons'][key]['sheet'] for key in additions}):
        return []
    return additions


def remote_changed_since_base(plan, content=None, *, prefetched_target=None):
    from .cloud_projects import CloudUnavailable, drive_pair_checksums, drive_pair_version, shared_publish_target, workbook_version

    if not plan.cloud_origin or not plan.cloud_base_state:
        return False
    try:
        if callable(prefetched_target):
            target = prefetched_target()
        elif prefetched_target is not None:
            target = prefetched_target
        else:
            target = shared_publish_target(plan.pk, plan.cloud_origin)
    except CloudUnavailable:
        return False
    if not target.get('excelId'):
        return False
    saved_checksums = plan.cloud_base_state.get('drive_checksums')
    latest_checksums = drive_pair_checksums(target)
    prior = plan.cloud_base_state.get('drive_pair')
    if not prior and not saved_checksums and not plan.cloud_workbook_version:
        return False
    latest = drive_pair_version(target)
    if saved_checksums and latest_checksums:
        unchanged = saved_checksums[3:] == latest_checksums[3:]
    elif prior and latest:
        unchanged = prior[3:] == latest[3:]
    else:
        unchanged = workbook_version(target) == plan.cloud_workbook_version
    return not unchanged


def merge_only_additions(plan, user, content=None, *, prefetched_target=None, prefetched_base=None):
    from .cloud_projects import drive_pair_checksums, drive_pair_version, open_cloud_project, shared_publish_target, workbook_version
    from .plan_workbook import EMPTY_SHEET, organize_project_sheets, store
    from .project_views import clear_plan_files

    if not plan.cloud_origin or not plan.cloud_base_state:
        return False
    base_now = prefetched_base if prefetched_base is not None else capture_base_state(plan, content, previous_base=plan.cloud_base_state)
    additions = added_buttons(plan.cloud_base_state, base_now)
    if not additions:
        return False
    if callable(prefetched_target):
        target = prefetched_target()
    elif prefetched_target is not None:
        target = prefetched_target
    else:
        target = shared_publish_target(plan.pk, plan.cloud_origin)
    if not target.get('excelId'):
        return False
    saved_checksums = plan.cloud_base_state.get('drive_checksums')
    latest_checksums = drive_pair_checksums(target)
    prior = plan.cloud_base_state.get('drive_pair')
    latest = drive_pair_version(target)
    if saved_checksums and latest_checksums:
        unchanged = saved_checksums[3:] == latest_checksums[3:]
    elif prior and latest:
        unchanged = prior[3:] == latest[3:]
    else:
        unchanged = workbook_version(target) == plan.cloud_workbook_version
    if unchanged:
        return False
    source = _read_pdf_source(plan)
    existing = set(PdfPlan.objects.values_list('pk', flat=True))
    remote, _ = open_cloud_project(plan.cloud_origin, user)
    if remote.pk == plan.pk:
        return False
    try:
        with open_plan_source('pdf', remote) as stream:
            if stream.read() != source:
                return False
        document = WorkbookDocument.objects.get(pk=plan.workbook_id)
        content = bytes(remote.workbook.content)
        specs = list(remote.workbook.plan_sheets.values('name', 'is_listing', 'is_primary', 'is_protected', 'listing_order', 'origin_uuid'))
        local_rows = {row.name: row for row in document.plan_sheets.all()}
        new_buttons = list(plan.markers.filter(pk__in=additions).order_by('pk'))
        try:
            for button in new_buttons:
                validate_button_sector(remote, button.sector_id, button.page, (button.x, button.y))
        except ValidationError:
            return False
        names = {}
        for button in new_buttons:
            name = button.sheet_name
            if name not in names:
                content, title = append_sheet(content, document.content, name, name)
                names[name] = title
                row = local_rows[name]
                specs.append({'name': title, 'is_listing': False, 'is_primary': False, 'is_protected': False,
                              'listing_order': 0, 'origin_uuid': row.origin_uuid})
        if sheet_names(remote.workbook.content) == [EMPTY_SHEET] and not remote.markers.exists() and not specs[0]['is_listing']:
            from .xlsx_package import remove_sheet
            content = remove_sheet(content, EMPTY_SHEET)
            specs = specs[1:]
        fields = [field.attname for field in PdfMarker._meta.fields if field.name not in ('id', 'plan', 'workbook')]
        restored = [{field: deepcopy(getattr(button, field)) for field in fields} for button in remote.markers.order_by('pk')]
        for button in new_buttons:
            item = {field: deepcopy(getattr(button, field)) for field in fields}
            item['sheet_name'] = names[button.sheet_name]
            if item['source_output'] == button.sheet_name:
                item['source_output'] = item['sheet_name']
            restored.append(item)
        from django.db import transaction
        # Keep imported source files alive while recreating their marker rows.
        with transaction.atomic():
            plan.markers.filter(pk__in=additions).update(source_workbook=None)
            plan.markers.all().delete()
            content = write_sheet_origins(content, {row['name']: row['origin_uuid'] for row in specs if row['origin_uuid']})
            document.plan_mode = remote.workbook.plan_mode
            document.save(update_fields=['plan_mode'])
            store(document, content, user)
            document.plan_sheets.all().delete()
            PlanWorkbookSheet.objects.bulk_create([PlanWorkbookSheet(workbook=document, created_by=user, **spec) for spec in specs])
            PdfMarker.objects.bulk_create([PdfMarker(plan=plan, workbook=document, **item) for item in restored])
            plan.name, plan.owner_username = remote.name, remote.owner_username
            plan.display_settings = remote.display_settings
            plan.sectors = remote.sectors
            plan.cloud_workbook_version = remote.cloud_workbook_version
            plan.workbook = document
            plan.save(update_fields=['name', 'owner_username', 'cloud_workbook_version', 'display_settings', 'sectors'])
            organize_project_sheets(plan, user)
            plan.workbook = WorkbookDocument.objects.get(pk=plan.workbook_id)
        return True
    finally:
        if remote.pk not in existing:
            clear_plan_files('pdf', remote)
