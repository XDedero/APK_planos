"""End-to-end checks for incremental APK updates across Edge delta, Python merge, SQLite, and frontend modules."""
import base64
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Border, Side
from pypdf import PdfWriter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))


def _make_pdf(pages=1, marker_bytes=b''):
    buf = io.BytesIO()
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=600, height=800)
    if marker_bytes:
        writer.add_metadata({'/Producer': marker_bytes.decode('ascii', errors='ignore')})
    writer.write(buf)
    return buf.getvalue()


def _make_workbook(sheets_spec, origin_map=None):
    from mobileApp.xlsx_package import write_sheet_origins

    wb = Workbook()
    thin = Side(style='thin', color='112233')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    first = True
    for name, title, formula_val, extra in sheets_spec:
        ws = wb.active if first else wb.create_sheet(title=name)
        first = False
        ws.title = name
        ws['A1'] = title
        ws['A1'].border = border
        ws['B1'] = 21
        ws['B2'] = '=B1*2'
        ws['C1'] = extra
    buf = io.BytesIO()
    wb.save(buf)
    raw = buf.getvalue()
    if origin_map:
        raw = write_sheet_origins(raw, origin_map)
    return raw


def _node_delta(wb_bytes, client_hashes=None):
    script = r"""
import { parseZip, computeWorkbookSheetHashes, computeSheetDelta, uint8ToBase64 } from './supabase-api/functions/mobile-api/xlsx_delta.mjs';
const chunks = [];
for await (const c of process.stdin) chunks.push(c);
const payload = JSON.parse(Buffer.concat(chunks).toString('utf8'));
const bytes = Uint8Array.from(Buffer.from(payload.wb_b64, 'base64'));
const zip = parseZip(bytes);
const { order, hashes } = await computeWorkbookSheetHashes(zip);
let result;
if (payload.mode === 'hashes') {
  result = { sheet_order: order, sheet_hashes: hashes };
} else {
  const delta = await computeSheetDelta(bytes, payload.client_hashes || {});
  result = {
    mode: delta.mode,
    full_required: delta.full_required,
    sheet_order: delta.sheet_order,
    sheet_hashes: delta.sheet_hashes,
    changed_sheets: delta.changed_sheets,
    deleted_sheets: delta.deleted_sheets,
    delta_xlsx_base64: delta.deltaBytes ? uint8ToBase64(delta.deltaBytes) : '',
  };
}
process.stdout.write(JSON.stringify(result));
"""
    inp = json.dumps({
        'wb_b64': base64.b64encode(wb_bytes).decode('ascii'),
        'mode': 'hashes' if client_hashes is None else 'delta',
        'client_hashes': client_hashes or {},
    }).encode('utf-8')
    proc = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        cwd=str(ROOT),
        input=inp,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f'Node delta failed ({proc.returncode}):\nSTDERR:\n{proc.stderr.decode("utf-8", "replace")}\nSTDOUT:\n{proc.stdout.decode("utf-8", "replace")}')
    return json.loads(proc.stdout.decode('utf-8'))


def run_cross_language_delta_tests():
    from django.core.files.uploadedfile import SimpleUploadedFile
    from mobileApp.views import validate_excel
    from mobileApp.xlsx_package import merge_sheet_delta, read_sheet_origins, sheet_names, sheet_revisions_bytes

    o1, o2, o_keep, o3, o4 = uuid4(), uuid4(), uuid4(), uuid4(), uuid4()
    v1 = _make_workbook(
        [
            ('Listado', 'Listado Principal', 42, 'OK'),
            ('Motor 1', 'Motor Bomba A', 42, 'Estable'),
            ('Motor 2', 'Motor Bomba Keep', 42, 'Intacto'),
            ('Motor 3', 'Motor Antiguo', 42, 'Quitar'),
        ],
        origin_map={'Listado': o1, 'Motor 1': o2, 'Motor 2': o_keep, 'Motor 3': o3},
    )
    # v2 adds Motor 4, edits Motor 1, keeps Listado & Motor 2 intact, removes Motor 3 (2/4 changed < 65% threshold -> delta!)
    v2 = _make_workbook(
        [
            ('Listado', 'Listado Principal', 42, 'OK'),
            ('Motor 1', 'Motor Bomba A-Mod', 42, 'Editado'),
            ('Motor 2', 'Motor Bomba Keep', 42, 'Intacto'),
            ('Motor 4', 'Motor Nuevo B', 42, 'Nuevo'),
        ],
        origin_map={'Listado': o1, 'Motor 1': o2, 'Motor 2': o_keep, 'Motor 4': o4},
    )

    py_v1 = sheet_revisions_bytes(v1)
    py_v2 = sheet_revisions_bytes(v2)
    assert py_v1['Listado'] == py_v2['Listado'], 'Python hash for untouched Listado must remain invariant'
    assert py_v1['Motor 2'] == py_v2['Motor 2'], 'Python hash for untouched Motor 2 must remain invariant'
    assert py_v1['Motor 1'] != py_v2['Motor 1']

    edge_v1 = _node_delta(v1)['sheet_hashes']
    edge_v2_hashes = _node_delta(v2)['sheet_hashes']
    assert edge_v1['Listado'] == edge_v2_hashes['Listado'], 'Edge hash for untouched Listado must remain invariant'
    assert edge_v1['Motor 2'] == edge_v2_hashes['Motor 2'], 'Edge hash for untouched Motor 2 must remain invariant'

    delta = _node_delta(v2, edge_v1)
    assert delta['mode'] == 'delta', delta
    assert not delta['full_required']
    assert delta['changed_sheets'] == ['Motor 1', 'Motor 4'], delta['changed_sheets']
    assert delta['deleted_sheets'] == ['Motor 3'], delta['deleted_sheets']
    delta_bytes = base64.b64decode(delta['delta_xlsx_base64'])
    assert 0 < len(delta_bytes) < len(v2)

    merged = merge_sheet_delta(
        v1,
        delta_bytes,
        deleted_sheets=delta['deleted_sheets'],
        sheet_order=delta['sheet_order'],
        sheet_origins={'Listado': o1, 'Motor 1': o2, 'Motor 2': o_keep, 'Motor 4': o4},
    )
    validate_excel(SimpleUploadedFile('merged.xlsx', merged), fast=True)
    assert sheet_names(merged) == ['Listado', 'Motor 1', 'Motor 2', 'Motor 4']
    merged_wb = load_workbook(io.BytesIO(merged), data_only=False)
    assert merged_wb['Listado']['A1'].value == 'Listado Principal'
    assert merged_wb['Listado']['A1'].border.left.style == 'thin'
    assert merged_wb['Motor 1']['A1'].value == 'Motor Bomba A-Mod'
    assert merged_wb['Motor 2']['A1'].value == 'Motor Bomba Keep'
    assert merged_wb['Motor 4']['A1'].value == 'Motor Nuevo B'
    assert merged_wb['Motor 4']['B2'].value == '=B1*2'
    assert read_sheet_origins(merged)['Motor 4'] == o4
    py_merged = sheet_revisions_bytes(merged)
    assert py_merged['Listado'] == py_v1['Listado'], 'Untouched sheet hash after merge_sheet_delta must match v1'
    assert py_merged['Motor 2'] == py_v1['Motor 2'], 'Untouched Motor 2 hash after merge_sheet_delta must match v1'
    print('[OK] cross-language Node delta -> Python merge_sheet_delta')


def run_backend_incremental_open_and_poll_tests():
    from django.test import Client
    from android_runtime import engine, views
    from android_runtime.models import RemoteReference
    from mobileApp.models import PdfMarker, PdfPlan, SavedProject

    pdf_v1 = _make_pdf(pages=1, marker_bytes=b'PDF-V1')
    pdf_v2 = _make_pdf(pages=2, marker_bytes=b'PDF-V2-CHANGED')
    o_list, o_m1, o_m2 = uuid4(), uuid4(), uuid4()
    mk1, mk2 = str(uuid4()), str(uuid4())

    wb_v1 = _make_workbook(
        [('Listado', 'Listado', 42, 'v1'), ('Motor 1', 'Ficha Motor 1', 42, 'orig')],
        origin_map={'Listado': o_list, 'Motor 1': o_m1},
    )
    wb_v3 = _make_workbook(
        [('Listado', 'Listado', 42, 'v1'), ('Motor 1', 'Ficha Motor 1', 42, 'orig'), ('Motor 2', 'Ficha Motor 2', 42, 'nuevo')],
        origin_map={'Listado': o_list, 'Motor 1': o_m1, 'Motor 2': o_m2},
    )

    state = {
        'revision': 'rev-10',
        'metadata_revision': 'm-1',
        'live_revision': '1:10:1:m1',
        'content_revision': 'c1',
        'pdf_bytes': pdf_v1,
        'wb_bytes': wb_v1,
        'supports_sheet_delta': True,
        'force_full_delta': False,
        'markers': [
            {'page': 1, 'x': 0.25, 'y': 0.25, 'label': 'Bomba 1', 'sheet': 'Motor 1', 'maintenance_key': mk1},
        ],
        'sheets_meta': [
            {'name': 'Listado', 'is_listing': True, 'is_primary': True, 'is_protected': True, 'listing_order': 1, 'origin_uuid': str(o_list)},
            {'name': 'Motor 1', 'is_listing': False, 'is_primary': False, 'is_protected': False, 'listing_order': 0, 'origin_uuid': str(o_m1)},
        ],
        'pdf_calls': 0,
        'wb_calls': 0,
        'meta_calls': 0,
        'delta_calls': 0,
        'sheet_cache': {},
    }

    cloud_id = 'cloud-inc-1'
    cloud_key = 'pk_inc_1'

    def current_item():
        src_md5 = hashlib.md5(state['pdf_bytes']).hexdigest()
        wb_md5 = hashlib.md5(state['wb_bytes']).hexdigest()
        cached_hashes = state['sheet_cache'].get(wb_md5)
        item = {
            'id': cloud_id,
            'projectKey': cloud_key,
            'name': 'Planta Incremental',
            'kind': 'pdf',
            'auto_save': False,
            'revision': state['revision'],
            'metadata_revision': state['metadata_revision'],
            'source': 'drv-pdf',
            'workbook': 'drv-wb',
            'source_md5': src_md5,
            'source_size': len(state['pdf_bytes']),
            'workbook_md5': wb_md5,
            'workbook_size': len(state['wb_bytes']),
            'supports_sheet_delta': state['supports_sheet_delta'],
            'sourceMetadata': {'id': 'drv-pdf', 'md5Checksum': src_md5, 'size': len(state['pdf_bytes'])},
            'workbookMetadata': {'id': 'drv-wb', 'name': 'Planta.xlsx', 'md5Checksum': wb_md5, 'size': len(state['wb_bytes'])},
            'owner_username': 'company_owner',
            'owner_name': 'Owner Test',
            'can_view': True,
            'can_edit': True,
            'can_edit_sectors': True,
            'can_manage': True,
            'is_owner': True,
        }
        if cached_hashes:
            item['sheet_hashes'] = cached_hashes
        return item

    def current_metadata():
        return {
            'name': 'Planta Incremental',
            'auto_save': False,
            'plan_mode': 'imported',
            'display_settings': {},
            'sectors': [],
            'sheets': list(state['sheets_meta']),
            'markers': list(state['markers']),
        }

    def fake_remote(path, data=None, *, output=None, method=None, timeout=None):
        if path == f'/projects/{cloud_id}' or path.startswith(f'/projects/{cloud_id}?meta='):
            return current_item()
        if path == f'/projects/{cloud_id}/live':
            return {
                'revision': state['live_revision'],
                'content_revision': state['content_revision'],
                'auto_save': False,
                'can_view': True,
                'can_edit': True,
                'can_edit_sectors': True,
                'can_manage': True,
                'is_owner': True,
            }
        if path == f'/projects/{cloud_id}/metadata':
            state['meta_calls'] += 1
            return current_metadata()
        if path == f'/projects/{cloud_id}/sheets-delta':
            state['delta_calls'] += 1
            if state['force_full_delta']:
                return {
                    'mode': 'full',
                    'full_required': True,
                    'metadata': current_metadata(),
                }
            res = _node_delta(state['wb_bytes'], (data or {}).get('sheet_hashes') or {})
            res['metadata'] = current_metadata()
            return res
        if path == '/files/drv-pdf':
            state['pdf_calls'] += 1
            if output is not None:
                Path(output).write_bytes(state['pdf_bytes'])
            return None
        if path == '/files/drv-wb':
            state['wb_calls'] += 1
            if output is not None:
                Path(output).write_bytes(state['wb_bytes'])
            return None
        raise AssertionError(f'Unexpected remote call: {path}')

    class FakeSessionClient:
        def __init__(self, principal=None):
            pass

        def request(self, path, data=None, **kwargs):
            return fake_remote(path, data, **kwargs)

    client = Client()

    with patch('android_runtime.cloud.request', side_effect=fake_remote), \
            patch('android_runtime.sync.request', side_effect=fake_remote), \
            patch('android_runtime.cloud.SessionClient', FakeSessionClient):
        # 1. First open (full download; edge sheet cache warmed from cloud/prior client)
        wb1_md5 = hashlib.md5(state['wb_bytes']).hexdigest()
        state['sheet_cache'][wb1_md5] = _node_delta(wb_v1)['sheet_hashes']
        resp = client.post(f'/api/projects/cloud/{cloud_id}/open/')
        assert resp.status_code == 200, resp.content
        payload1 = resp.json()['plan']
        assert state['pdf_calls'] == 1
        assert state['wb_calls'] == 1
        plan = PdfPlan.objects.get(cloud_key=cloud_key)
        initial_plan_pk = plan.pk
        initial_wb_pk = plan.workbook_id
        initial_marker1_pk = PdfMarker.objects.get(plan=plan, label='Bomba 1').pk
        initial_src_rev = payload1['source_revision']
        initial_m1_sheet_rev = payload1['sheet_revisions']['Motor 1']
        assert payload1['markers'][0]['workbook']['sheet_revision'] == initial_m1_sheet_rev

        # 2. Zero changes -> zero file/metadata downloads
        resp = client.post(f'/api/projects/cloud/{cloud_id}/open/')
        assert resp.status_code == 200
        counts = (state['pdf_calls'], state['wb_calls'], state['meta_calls'], state['delta_calls'])
        assert counts == (1, 1, 1, 0), f'Expected (1,1,1,0), got {counts}'

        # 3. Metadata-only change (button moved + renamed, workbook unchanged)
        state['revision'] = 'rev-11'
        state['metadata_revision'] = 'm-2'
        state['markers'] = [
            {'page': 1, 'x': 0.50, 'y': 0.40, 'label': 'Bomba 1 Movida', 'sheet': 'Motor 1', 'maintenance_key': mk1},
        ]
        wb_rev_before_meta = plan.workbook.revision
        resp = client.post(f'/api/projects/cloud/{cloud_id}/open/')
        assert resp.status_code == 200, resp.content
        payload2 = resp.json()['plan']
        assert state['pdf_calls'] == 1, 'PDF must NOT re-download on metadata change'
        assert state['wb_calls'] == 1, 'Workbook must NOT re-download on metadata change'
        assert state['meta_calls'] == 2, 'Only /metadata should be fetched'
        plan.refresh_from_db()
        assert plan.pk == initial_plan_pk
        assert plan.workbook_id == initial_wb_pk
        assert plan.workbook.revision == wb_rev_before_meta
        m1 = PdfMarker.objects.get(pk=initial_marker1_pk)
        assert m1.label == 'Bomba 1 Movida' and abs(m1.x - 0.50) < 1e-6
        assert payload2['source_revision'] == initial_src_rev
        assert payload2['sheet_revisions']['Motor 1'] == initial_m1_sheet_rev

        # 4. PDF unchanged, new button with new Excel sheet -> uses /sheets-delta!
        state['revision'] = 'rev-12'
        state['metadata_revision'] = 'm-3'
        state['wb_bytes'] = wb_v3
        state['markers'] = [
            {'page': 1, 'x': 0.50, 'y': 0.40, 'label': 'Bomba 1 Movida', 'sheet': 'Motor 1', 'maintenance_key': mk1},
            {'page': 1, 'x': 0.70, 'y': 0.65, 'label': 'Bomba 2 Nueva', 'sheet': 'Motor 2', 'maintenance_key': mk2},
        ]
        state['sheets_meta'].append(
            {'name': 'Motor 2', 'is_listing': False, 'is_primary': False, 'is_protected': False, 'listing_order': 0, 'origin_uuid': str(o_m2)},
        )
        resp = client.post(f'/api/projects/cloud/{cloud_id}/open/')
        assert resp.status_code == 200, resp.content
        payload3 = resp.json()['plan']
        assert state['pdf_calls'] == 1, 'PDF must NOT re-download when only workbook/buttons change'
        assert state['wb_calls'] == 1, 'Full XLSX must NOT download when sheets-delta succeeds'
        assert state['delta_calls'] == 1
        plan.refresh_from_db()
        assert plan.pk == initial_plan_pk
        assert plan.workbook_id == initial_wb_pk
        assert PdfMarker.objects.filter(pk=initial_marker1_pk).exists()
        assert payload3['source_revision'] == initial_src_rev
        assert payload3['sheet_revisions']['Motor 1'] == initial_m1_sheet_rev, 'Untouched button sheet revision must stay identical!'
        assert payload3['sheet_revisions']['Motor 2'], 'New sheet revision must be exposed'
        assert len(payload3['markers']) == 2
        m1_json = next(m for m in payload3['markers'] if m['label'] == 'Bomba 1 Movida')
        m2_json = next(m for m in payload3['markers'] if m['label'] == 'Bomba 2 Nueva')
        assert m1_json['workbook']['sheet_revision'] == initial_m1_sheet_rev
        assert m2_json['workbook']['sheet_revision'] == payload3['sheet_revisions']['Motor 2']

        # 5. Live background poll uses incremental fetch too (no PDF download, uses sheets-delta when full_required=False)
        wb_v4 = _make_workbook(
            [('Listado', 'Listado', 42, 'v1'), ('Motor 1', 'Ficha Motor 1', 42, 'orig'), ('Motor 2', 'Ficha Motor 2 Editada', 42, 'editada')],
            origin_map={'Listado': o_list, 'Motor 1': o_m1, 'Motor 2': o_m2},
        )
        state['revision'] = 'rev-13'
        state['metadata_revision'] = 'm-4'
        state['live_revision'] = '1:13:4:m2'
        state['content_revision'] = 'c2'
        state['wb_bytes'] = wb_v4
        views._poll_remote_live_once(engine.active_directory, plan.pk, cloud_id, cloud_key)
        assert state['pdf_calls'] == 1, 'Live poll must skip unchanged PDF'
        assert state['wb_calls'] == 1, 'Live poll must use sheets-delta instead of full XLSX'
        assert state['delta_calls'] == 2
        plan.refresh_from_db()
        from mobileApp.pdf_views import pdf_data
        polled_data = pdf_data(plan)
        assert polled_data['sheet_revisions']['Motor 1'] == initial_m1_sheet_rev
        assert polled_data['sheet_revisions']['Motor 2'] != payload3['sheet_revisions']['Motor 2']

        # 6. Force full fallback (PDF still unchanged, cold cache clears) -> downloads XLSX only & re-seeds hashes from delta_resp
        state['revision'] = 'rev-14'
        state['metadata_revision'] = 'm-5'
        state['force_full_delta'] = True
        wb_v5 = _make_workbook(
            [('Listado', 'Listado', 42, 'v1'), ('Motor 1', 'Ficha Motor 1', 42, 'orig'), ('Motor 2', 'Ficha Motor 2 Fallback', 42, 'fb')],
            origin_map={'Listado': o_list, 'Motor 1': o_m1, 'Motor 2': o_m2},
        )
        state['wb_bytes'] = wb_v5
        resp = client.post(f'/api/projects/cloud/{cloud_id}/open/')
        assert resp.status_code == 200
        assert state['pdf_calls'] == 1, 'Fallback workbook download still skips unchanged PDF!'
        assert state['wb_calls'] == 2
        state['force_full_delta'] = False

        # 6b. Cold-cache first-delta fallback populates edge_sheet_hashes so the following edit uses sheets-delta with 0 full downloads
        ref_row = RemoteReference.objects.get(pk=cloud_key)
        ref_meta = dict(ref_row.metadata or {})
        ref_meta.pop('edge_sheet_hashes', None)
        ref_meta.pop('local_sheet_hashes', None)
        ref_row.metadata = ref_meta
        ref_row.save(update_fields=['metadata'])
        wb_v5b = _make_workbook(
            [('Listado', 'Listado', 42, 'v1'), ('Motor 1', 'Ficha Motor 1', 42, 'orig'), ('Motor 2', 'Ficha Motor 2 ColdDelta', 42, 'cold')],
            origin_map={'Listado': o_list, 'Motor 1': o_m1, 'Motor 2': o_m2},
        )
        state['revision'] = 'rev-14b'
        state['metadata_revision'] = 'm-5b'
        state['wb_bytes'] = wb_v5b
        resp = client.post(f'/api/projects/cloud/{cloud_id}/open/')
        assert resp.status_code == 200
        assert state['wb_calls'] == 3, f'Cold delta fallback must fetch full once, got {state["wb_calls"]}'
        assert state['delta_calls'] == 4
        wb_v5c = _make_workbook(
            [('Listado', 'Listado', 42, 'v1'), ('Motor 1', 'Ficha Motor 1', 42, 'orig'), ('Motor 2', 'Ficha Motor 2 WarmAfterCold', 42, 'warm')],
            origin_map={'Listado': o_list, 'Motor 1': o_m1, 'Motor 2': o_m2},
        )
        state['revision'] = 'rev-14c'
        state['metadata_revision'] = 'm-5c'
        state['wb_bytes'] = wb_v5c
        resp = client.post(f'/api/projects/cloud/{cloud_id}/open/')
        assert resp.status_code == 200
        assert state['wb_calls'] == 3, 'Hashes captured from cold delta_resp must enable subsequent sheets-delta!'
        assert state['delta_calls'] == 5

        # 7. Unsynced local draft protection -> never overwrites pending edits
        draft_obj = PdfPlan.objects.create(
            draft_of=plan, draft_user=engine.current_user(), draft_dirty=True,
            name='Mi Borrador', source=plan.source, size=plan.size, pages=plan.pages,
            imported_by=engine.current_user(),
        )
        state['revision'] = 'rev-15'
        state['metadata_revision'] = 'm-6'
        resp = client.post(f'/api/projects/cloud/{cloud_id}/open/')
        assert resp.status_code == 200
        assert 'cambios locales' in resp.json()['warning'].lower()
        assert state['delta_calls'] == 5
        draft_obj.delete()

        # 8. Changed PDF replaces PDF cleanly
        state['pdf_bytes'] = pdf_v2
        resp = client.post(f'/api/projects/cloud/{cloud_id}/open/')
        assert resp.status_code == 200
        payload_pdf2 = resp.json()['plan']
        assert state['pdf_calls'] == 2
        assert payload_pdf2['source_revision'] != initial_src_rev
        assert len(payload_pdf2['pages']) == 2
    print('[OK] backend incremental open_project & _poll_remote_live_once across all scenarios')


def run_frontend_vm_tests():
    script = r"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

function makeElement(tag = 'div', id = '') {
  const attrs = new Map();
  const classes = new Set();
  const children = [];
  const listeners = new Map();
  const styleProps = new Map();
  const style = new Proxy({
    setProperty(k, v) { styleProps.set(k, String(v)); },
    getPropertyValue(k) { return styleProps.get(k) || ''; },
  }, {
    set(t, k, v) { t[k] = v; return true; },
    get(t, k) { return t[k] ?? ''; },
  });
  let elemId = id;
  let innerHtml = '';
  const el = {
    tagName: tag.toUpperCase(),
    get id() { return elemId; },
    set id(v) { elemId = String(v || ''); if (elemId) elements.set(elemId, el); },
    get innerHTML() { return innerHtml; },
    set innerHTML(html) {
      innerHtml = String(html || '');
      for (const m of innerHtml.matchAll(/id="([^"]+)"/g)) {
        if (!elements.has(m[1])) makeElement('div', m[1]);
      }
    },
    hidden: false,
    disabled: false,
    readOnly: false,
    value: '',
    textContent: '',
    dataset: {},
    style,
    children,
    options: [],
    scrollTop: 0,
    scrollLeft: 0,
    clientWidth: 800,
    clientHeight: 600,
    isConnected: true,
    classList: {
      add(...cs) { cs.forEach(c => classes.add(c)); },
      remove(...cs) { cs.forEach(c => classes.delete(c)); },
      toggle(c, f) { const on = f === undefined ? !classes.has(c) : Boolean(f); if (on) classes.add(c); else classes.delete(c); return on; },
      contains(c) { return classes.has(c); },
    },
    setAttribute(k, v) { attrs.set(k, String(v)); },
    getAttribute(k) { return attrs.get(k); },
    hasAttribute(k) { return attrs.has(k); },
    scrollWidth: 800,
    scrollHeight: 600,
    offsetWidth: 800,
    offsetHeight: 600,
    append(...nodes) { for (const n of nodes) { if (n && typeof n === 'object') { n.parentNode = el; children.push(n); } } },
    prepend(...nodes) { for (const n of nodes.reverse()) { if (n && typeof n === 'object') { n.parentNode = el; children.unshift(n); } } },
    before() {},
    after() {},
    insertBefore(n) { if (n && typeof n === 'object') { n.parentNode = el; children.unshift(n); } return n; },
    replaceChildren(...nodes) { children.length = 0; el.append(...nodes); },
    remove() { const idx = el.parentNode?.children.indexOf(el) ?? -1; if (idx >= 0) el.parentNode.children.splice(idx, 1); el.parentNode = null; },
    querySelector(sel) {
      if (sel.startsWith('#')) return elements.get(sel.slice(1)) || null;
      const m = sel.match(/\[data-area-marker-id="([^"]+)"\]/);
      if (m) return children.find(c => String(c.dataset?.areaMarkerId) === m[1]) || null;
      return null;
    },
    querySelectorAll() { return []; },
    addEventListener(type, fn) { if (!listeners.has(type)) listeners.set(type, []); listeners.get(type).push(fn); },
    removeEventListener(type, fn) { const arr = listeners.get(type); if (arr) listeners.set(type, arr.filter(x => x !== fn)); },
    dispatchEvent(evt) { for (const fn of listeners.get(evt.type) || []) fn(evt); return true; },
    getContext() {
      return {
        canvas: el,
        scale() {}, setTransform() {}, clearRect() {}, save() {}, restore() {},
        fillRect() {}, strokeRect() {}, drawImage() {}, beginPath() {}, moveTo() {}, lineTo() {}, stroke() {},
      };
    },
    cloneNode() { return makeElement(tag); },
    contains(other) { return other === el || children.includes(other); },
    closest() { return null; },
    scrollTo() {},
    scrollIntoView() {},
    focus() {},
    setPointerCapture() {},
    matches() { return false; },
    getBoundingClientRect() { return { left: 0, top: 0, width: 800, height: 600 }; },
  };
  if (id) elements.set(id, el);
  return el;
}

const elements = new Map();
const store = new Map();
class CustomEventShim extends Event { constructor(type, opts = {}) { super(type, opts); this.detail = opts.detail; } }
const pvRequests = [];
let slowSignal = false;
const slowSyncEvents = [];
let syncListCalls = 0;
const sandbox = {
  console,
  Map, Set, URL, URLSearchParams, Event, CustomEvent: CustomEventShim, AbortController,
  Option: function(t, v){ return { text: t, value: v }; },
  Promise, Object, Array, Number, String, Boolean, Math, JSON, Date,
  devicePixelRatio: 1, innerWidth: 1024, innerHeight: 768,
  matchMedia: () => ({ matches: false, addEventListener() {}, removeEventListener() {} }),
  getComputedStyle: () => ({ getPropertyValue: () => '' }),
  setTimeout, clearTimeout, requestAnimationFrame: (fn) => setTimeout(fn, 0), cancelAnimationFrame: clearTimeout,
  atob: (s) => Buffer.from(s, 'base64').toString('binary'),
  localStorage: {
    getItem: (k) => store.get(k) ?? null,
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  },
  location: { href: 'http://localhost/' },
  defaultPlanButtonColor: '#2563eb',
  appState: { user: { id: 1 } },
  relOffline: { offline: false, draftsFor: async () => null },
  appSignalMeter: { isSlow: () => slowSignal },
  projectWorkspace: {
    showSlowCloudSync(msg) { slowSyncEvents.push(['show', msg]); },
    hideSlowCloudSync(msg) { slowSyncEvents.push(['hide', msg]); },
    keepOnDevice() {},
    listSaved() { syncListCalls += 1; },
  },
  confirmAppAction: async () => true,
  csrfToken: () => 'csrf-tok',
  fetch: async (url, opts = {}) => {
    const u = String(url);
    pvRequests.push({ url: u, method: opts.method || 'GET' });
    const body = u.includes('/version/')
      ? { auto_save: true, stale: true, verified: true, remote: true, live_revision: 'rev-live-2', refresh_url: '/api/projects/cloud/c1/open/' }
      : { plan: { id: 5, cloud_origin: 'c1', auto_save: false, project_version: 'v2', live_revision: 'rev-live-2', version_url: '/version/', markers: [] } };
    return { ok: true, status: 200, json: async () => body };
  },
  document: {
    activeElement: null,
    body: Object.assign(makeElement('body'), { style: { overflow: '' } }),
    getElementById: (id) => elements.get(id) || null,
    createElement: (tag) => makeElement(tag),
    createElementNS: (_ns, tag) => makeElement(tag),
    createDocumentFragment: () => makeElement('fragment'),
    querySelector: () => null,
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {},
  },
  ResizeObserver: class { observe() {} disconnect() {} },
  navigator: { onLine: true },
  addEventListener() {},
  removeEventListener() {},
  dispatchEvent() {},
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;
const ctx = vm.createContext(sandbox);

// 1. Test plan-versions.js (mandatory auto_save silent update, zero blocking modal, slow-signal banner)
vm.runInContext(fs.readFileSync('android/app/src/main/assets/static/mobileApp/plan-versions.js', 'utf8'), ctx);
assert.equal(elements.get('planUpdateDialog'), undefined, 'Obsolete #planUpdateDialog must not be created');
slowSignal = true;
const freshPlan = await ctx.window.planVersions.beforeOpen({
  id: 5, name: 'Plano A', auto_save: false, has_pending_changes: true, project_version: 'v1', version_url: '/version/',
});
assert.equal(freshPlan.project_version, 'v2');
assert.equal(freshPlan.auto_save, true, 'beforeOpen must enforce auto_save = true silently');
assert.ok(syncListCalls >= 1, 'Remote refresh must notify library listSaved');
assert.deepEqual(slowSyncEvents, [
  ['show', 'Señal lenta: cargando plano de la nube…'],
  ['hide', 'Plano actualizado desde la nube.'],
]);

// 2. Test pdf-viewer.js source reuse & incremental DOM marker updates
vm.runInContext(fs.readFileSync('android/app/src/main/assets/static/mobileApp/pdf-viewer.js', 'utf8'), ctx);
let getDocCalls = 0;
const container = makeElement('div', 'pdfContainer');
const viewer = new ctx.window.PdfPlanViewer(container, {});
const fakePage = {
  getViewport: ({ scale }) => ({ width: 600 * scale, height: 800 * scale }),
  render: () => ({ promise: Promise.resolve(), cancel() {} }),
  cleanup() {},
};
viewer.libraryPromise = Promise.resolve({
  GlobalWorkerOptions: {},
  version: '4.0.0',
  getDocument() {
    getDocCalls += 1;
    return { promise: Promise.resolve({ numPages: 1, getPage: async () => fakePage, destroy: async () => {} }), destroy: async () => {} };
  },
});
await viewer.load('/src.pdf', [{ id: 10, page: 1, x: 0.2, y: 0.2, label: 'M1' }], 1, null, 'src-rev-1');
assert.equal(getDocCalls, 1);
const btnBefore = viewer.buttons.get(10);
assert.ok(btnBefore);
let viewChanged = 0;
container.addEventListener('plan-view-changed', () => { viewChanged += 1; });
await viewer.load('/src.pdf', [{ id: 10, page: 1, x: 0.2, y: 0.2, label: 'M1' }, { id: 11, page: 1, x: 0.5, y: 0.5, label: 'M2' }], 1, null, 'src-rev-1');
assert.equal(getDocCalls, 1, 'Same sourceUrl + sourceRevision must NOT reload PDF.js');
assert.equal(viewChanged, 0, 'Marker update alone must NOT emit plan-view-changed');
assert.equal(viewer.buttons.get(10), btnBefore, 'Untouched marker button DOM node must be preserved');
assert.ok(viewer.buttons.get(11), 'New marker must be added incrementally');
await viewer.load('/src.pdf', [{ id: 10, page: 1, x: 0.2, y: 0.2, label: 'M1' }], 1, null, 'src-rev-2');
assert.equal(getDocCalls, 2, 'Changed sourceRevision must reload PDF.js');

// 3. Test workbook-editor.js per-sheet cache and live refresh skipping reload
vm.runInContext(fs.readFileSync('android/app/src/main/assets/static/mobileApp/workbook-editor.js', 'utf8'), ctx);
let metaRequests = 0;
const editor = new ctx.window.WorkbookEditor({
  request: async (url) => {
    if (String(url).includes('/tiles/')) return { cells: [] };
    metaRequests += 1;
    return {
      id: 99,
      name: 'Libro.xlsx',
      revision: metaRequests === 1 ? 'r10' : `r${9 + metaRequests}`,
      metadata_url: '/api/pdf/workbooks/99/metadata/',
      can_edit: true,
      sheets: [
        { name: 'Hoja1', rows: 10, columns: 5, sheet_revision: metaRequests === 1 ? 'sr-1' : `sr-${metaRequests}`, layout: {} },
        { name: 'Hoja2', rows: 10, columns: 5, sheet_revision: 'sr-sibling', layout: {} },
      ],
      initial_tile: { sheet: 'Hoja1', row: 1, col: 1, cells: [{ row: 1, col: 1, value: 'OK', text: 'OK' }] },
    };
  },
});
await editor.open({ id: 99, metadata_url: '/api/pdf/workbooks/99/metadata/', preferred_sheet: 'Hoja1', revision: 'r10', sheet_revision: 'sr-1' });
assert.equal(metaRequests, 1);
editor.close(true);
// Reopen untouched sheet after sibling edit bumped workbook revision to r11, keeping Hoja1 sheet_revision sr-1
await editor.open({ id: 99, metadata_url: '/api/pdf/workbooks/99/metadata/', preferred_sheet: 'Hoja1', revision: 'r11', sheet_revision: 'sr-1' });
assert.equal(metaRequests, 1, 'Matching sheet_revision must hit openCache with 0 requests even after sibling revision bump');
assert.equal(editor.metadata.revision, 'r11');

// Live refresh for sibling sheet only -> stays open, 0 reloads
let reloadCalls = 0;
const origReload = editor.reload.bind(editor);
editor.reload = async (...args) => { reloadCalls += 1; return origReload(...args); };
editor.refreshLive({
  workbook: { id: 99, revision: 'r12' },
  sheet_revisions: { Hoja1: 'sr-1', Hoja2: 'sr-sibling-edited' },
  markers: [],
});
assert.equal(reloadCalls, 0);
assert.equal(editor.metadata.revision, 'r12');

// Live refresh for CURRENT sheet -> reloads with forceFresh
editor.refreshLive({
  workbook: { id: 99, revision: 'r13' },
  sheet_revisions: { Hoja1: 'sr-2' },
  markers: [],
});
await new Promise(r => setTimeout(r, 20));
assert.equal(reloadCalls, 1);
assert.equal(metaRequests, 2);

// markStale() auto-reloads latest version immediately without manual Reload lock
editor.pending.set('Hoja1!1:1', { sheet: 'Hoja1', row: 1, col: 1, value: 'temp' });
editor.markStale();
await new Promise(r => setTimeout(r, 20));
assert.equal(editor.pending.size, 0, 'markStale must clear stale local pending queue before reload');
assert.equal(reloadCalls, 2, 'markStale must trigger automatic reload(true)');
assert.equal(metaRequests, 3);
console.log('[OK] frontend VM tests (plan-versions, pdf-viewer, workbook-editor)');
"""
    proc = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise AssertionError(f'Frontend VM test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}')
    print(proc.stdout.strip())


if __name__ == '__main__':
    DATA_DIR = TemporaryDirectory(prefix='apk-inc-sync-', ignore_cleanup_errors=True)
    try:
        os.environ.update({
            'DJANGO_SETTINGS_MODULE': 'android_runtime.settings',
            'PLANOS_ANDROID_DATA': DATA_DIR.name,
            'PLANOS_ANDROID_SECRET': 'inc-update-secret-key-12345',
        })
        import django
        django.setup()
        from android_runtime import engine

        config = json.loads((ROOT / 'web/app-config.json').read_text(encoding='utf-8'))
        config['automaticSync'] = False
        engine.initialize(DATA_DIR.name, json.dumps(config))
        engine.activate({
            'user': {
                'company_id': '11111111-1111-4111-8111-111111111111',
                'company_name': 'Empresa Test',
                'principal_id': 'owner:1',
                'username': 'company_owner',
                'first_name': 'Owner',
                'last_name': 'Test',
                'rut': '11111111-1',
                'role': 'administrator',
                'primary_administrator': True,
                'base_color': '#0f5c4d',
                'brand_revision': 1,
                'logo_base64': '',
            },
            'access_token': 'a' * 64,
            'refresh_token': 'b' * 64,
            'offline_until': 2_999_999_999,
        })
        engine.resource('/')

        run_cross_language_delta_tests()
        run_backend_incremental_open_and_poll_tests()
        run_frontend_vm_tests()
        print('ALL INCREMENTAL APK UPDATE CHECKS PASSED')
    finally:
        from django.db import connections
        connections.close_all()
        shutil.rmtree(DATA_DIR.name, ignore_errors=True)
