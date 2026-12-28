import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const STATIC = path.join(ROOT, 'android/app/src/main/assets/static/mobileApp');

const read = (p) => fs.readFileSync(p, 'utf8');

function createMockElement(tag = 'div') {
  return {
    tagName: tag.toUpperCase(),
    className: '',
    textContent: '',
    innerHTML: '',
    returnValue: '',
    disabled: false,
    children: [],
    attributes: {},
    style: {},
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k]; },
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = [...nodes]; },
    remove() { this.removed = true; },
    addEventListener(type, fn) {
      this._listeners ??= {};
      this._listeners[type] ??= [];
      this._listeners[type].push(fn);
    },
    dispatch(type, event = {}) {
      for (const fn of (this._listeners?.[type] || [])) fn(event);
    },
    showModal() { this.open = true; },
    close(val = 'cancel') {
      this.returnValue = val;
      this.open = false;
      this.dispatch('close');
    },
    querySelector(sel) {
      if (sel === 'h2') return (this._h2 ??= createMockElement('h2'));
      if (sel === 'p') return (this._p ??= createMockElement('p'));
      if (sel === '[value="accept"]') return (this._accept ??= createMockElement('button'));
      this._selectors ??= new Map();
      if (!this._selectors.has(sel)) this._selectors.set(sel, createMockElement('div'));
      return this._selectors.get(sel);
    },
    querySelectorAll() { return []; },
  };
}

test('confirmPlanDeletion renders PWA metadata, duplicate warning, and red confirm button', async () => {
  const dialog = createMockElement('dialog');
  const body = createMockElement('body');
  const windowObj = { document: null };
  const document = {
    body,
    createElement: (tag) => (tag === 'dialog' ? dialog : createMockElement(tag)),
    querySelector: () => null,
  };
  windowObj.document = document;
  vm.runInNewContext(read(path.join(STATIC, 'app-confirm.js')), { window: windowObj, document, Date });

  assert.equal(typeof windowObj.confirmPlanDeletion, 'function');
  const promise = windowObj.confirmPlanDeletion({
    name: 'MOTORES VTI 15-12-2026',
    date: '2026-12-15T12:00:00Z',
    markerCount: 14,
    cloudKey: 'project_982e4a7eb7c0485abb839b014444c825',
    duplicateWarning: true,
    actionLabel: 'Sí, eliminar este plano',
  });

  assert.equal(dialog.className, 'app-confirm app-confirm--plan-delete');
  assert.equal(dialog.querySelector('h2').textContent, 'Confirmar eliminación de plano');
  const accept = dialog.querySelector('[value="accept"]');
  assert.equal(accept.textContent, 'Sí, eliminar este plano');
  assert.equal(accept.className, 'btn btn-danger');
  const msgChildren = dialog.querySelector('p').children;
  assert.equal(msgChildren.length, 2);
  const summaryRows = msgChildren[0].children.map(row => row.children.map(c => c.textContent));
  assert.deepEqual(summaryRows[0], ['Plano', 'MOTORES VTI 15-12-2026']);
  assert.ok(summaryRows.some(r => r[0] === 'Botones' && r[1] === '14'));
  assert.ok(summaryRows.some(r => r[0] === 'Identificador' && r[1] === '4444c825'));
  assert.equal(msgChildren[1].className, 'app-confirm-warning');
  assert.equal(msgChildren[1].getAttribute('role'), 'alert');
  assert.match(msgChildren[1].textContent, /nombre parecido/i);

  dialog.close('accept');
  assert.equal(await promise, true);
  assert.equal(dialog.className, 'app-confirm');
});

test('offline.js exposes strict samePlanIdentity, purgeByTombstones, and notifyCatalogChanged', async () => {
  const cleared = [];
  const events = [];
  let rejectClear = false;
  const windowObj = {
    fetch: async (url) => {
      if (url === '/api/native/state/') {
        return {
          ok: true,
          json: async () => ({
            rows: [
              { entity: 'key_conflict', plan_id: 5, state: 'conflict' },
              { entity: 'pdf/key_error_op', plan_id: 999, state: 'error' },
              { detail_url: 'https://app.local/api/pdf/plans/7/?v=1', state: 'pending' },
            ],
          }),
        };
      }
      if (url === '/api/native/copies/') {
        return {
          ok: true,
          json: async () => ({
            plans: [
              { plan_id: 1, kind: 'pdf', cloud_key: 'key_a', cloud_origin: 'orig_a', clear_url: '/clear/1' },
              { plan_id: 2, kind: 'pdf', cloud_key: 'key_b', cloud_origin: 'orig_b', clear_url: '/clear/2' },
              { plan_id: 3, kind: 'pdf', cloud_key: 'key_dirty', cloud_origin: 'orig_dirty', has_pending_changes: true, clear_url: '/clear/3' },
              { plan_id: 4, kind: 'pdf', cloud_key: 'key_err_status', cloud_origin: 'orig_err_status', cloud_status: 'error', clear_url: '/clear/4' },
              { plan_id: 5, kind: 'pdf', cloud_key: 'key_conflict', cloud_origin: 'orig_conflict', clear_url: '/clear/5' },
              { plan_id: 6, kind: 'pdf', cloud_key: 'key_error_op', cloud_origin: 'orig_error_op', clear_url: '/clear/6' },
              { plan_id: 7, kind: 'pdf', cloud_key: 'key_detail_match', cloud_origin: 'orig_detail', detail_url: '/api/pdf/plans/7/', clear_url: '/clear/7' },
            ],
          }),
        };
      }
      if (rejectClear) return { ok: false, json: async () => ({ error: 'Pendiente' }) };
      cleared.push(url);
      return { ok: true, json: async () => ({}) };
    },
    addEventListener: () => {},
    dispatchEvent: (e) => events.push(e),
    planosNative: { bridge: async () => ({}) },
  };
  const document = {
    body: createMockElement('body'),
    createElement: createMockElement,
    querySelector: () => null,
    getElementById: () => null,
    addEventListener: () => {},
  };
  const code = read(path.join(ROOT, 'web/native/offline.js'));
  vm.runInNewContext(code, {
    window: windowObj,
    fetch: windowObj.fetch,
    document,
    navigator: { onLine: true },
    Event: class Event { constructor(t) { this.type = t; } },
    CustomEvent: class CustomEvent { constructor(t, o) { this.type = t; this.detail = o?.detail; } },
    console,
    URL,
    Date,
    Set,
    Array,
    JSON,
  });

  const { samePlanIdentity, purgeByTombstones, notifyCatalogChanged } = windowObj.relOffline;
  assert.equal(samePlanIdentity({ kind: 'pdf', plan_id: 1, cloud_key: 'key_a' }, { kind: 'pdf', plan_id: 1, cloud_key: 'key_b' }), false);
  assert.equal(samePlanIdentity({ kind: 'pdf', plan_id: 1, cloud_key: 'key_a' }, { kind: 'pdf', plan_id: 99, cloud_key: 'key_a' }), true);
  assert.equal(samePlanIdentity({ kind: 'pdf', plan_id: 1, cloud_origin: 'orig_a' }, { kind: 'pdf', plan_id: 2, cloud_origin: 'orig_b' }), false);
  assert.equal(samePlanIdentity({ kind: 'pdf', plan_id: 5 }, { kind: 'pdf', plan_id: 5 }), true);

  const removed = await purgeByTombstones([
    { cloud_key: 'key_a', cloud_origin: 'orig_a' },
    { cloud_key: 'key_dirty', cloud_origin: 'orig_dirty' },
    { cloud_key: 'key_err_status', cloud_origin: 'orig_err_status' },
    { cloud_key: 'key_conflict', cloud_origin: 'orig_conflict' },
    { cloud_key: 'key_error_op', cloud_origin: 'orig_error_op' },
    { cloud_key: 'key_detail_match', cloud_origin: 'orig_detail' },
  ]);
  assert.equal(removed, 1);
  assert.deepEqual(cleared, ['/clear/1']);
  assert.ok(events.some(e => e.type === 'pwa-downloads-changed'));

  // Rejected clear (e.g. HTTP 409) must not increment removed count.
  rejectClear = true;
  const rejectedRemoved = await purgeByTombstones([{ cloud_key: 'key_b', cloud_origin: 'orig_b' }]);
  assert.equal(rejectedRemoved, 0);

  notifyCatalogChanged({ action: 'deleted', cloud_key: 'key_b' });
  assert.ok(events.some(e => e.type === 'pwa-catalog-changed' && e.detail.cloud_key === 'key_b'));
});

test('project-workflow.js protects open plans and prevents ghost plans from flashing in modal', () => {
  const wf = read(path.join(STATIC, 'project-workflow.js'));
  const helperStart = wf.indexOf('async function isOpenPlanProtectedFromDeletion');
  const helperSlice = wf.slice(helperStart, wf.indexOf('async function listSaved', helperStart));
  assert.match(helperSlice, /\['pending', 'error'\]\.includes\(plan\.cloud_status\)/);
  assert.match(helperSlice, /plan\._projectDirty/);
  assert.match(helperSlice, /plan\._fromOfflineCache/);
  assert.match(helperSlice, /window\.relOffline\?\.liveSending/);
  assert.match(helperSlice, /row\.state === 'done'/);
  assert.match(helperSlice, /rowKey\.endsWith\('\/' \+ planKey\)/);

  const missingStart = wf.indexOf('const missing = Object.entries(data.availability');
  const missingSlice = wf.slice(missingStart, wf.indexOf('if (!statusOnly', missingStart));
  assert.match(missingSlice, /isOpenPlanProtectedFromDeletion\(currentPlan\)/);

  const tombStart = wf.indexOf('const tombstones = Array.isArray(deleted)');
  const tombSlice = wf.slice(tombStart, wf.indexOf('const revChanged =', tombStart));
  assert.match(tombSlice, /isOpenPlanProtectedFromDeletion\(openPlanRef\)/);

  // 211c32b: no stale sessionStorage cache flash when opening saved plans modal
  const showSavedStart = wf.indexOf('function showSaved(');
  const showSavedSlice = wf.slice(showSavedStart, wf.indexOf('async function showCloudProjects', showSavedStart));
  assert.equal(showSavedSlice.includes('readCachedCloudRows'), false);
  assert.match(showSavedSlice, /cloudFailed = false/);
  assert.match(showSavedSlice, /showCloudProjects\(\{ quiet: false, force: true \}\)/);
  assert.match(wf, /Cargando planos guardados…/);
  assert.match(wf, /No se pudo consultar la lista de la nube\. Pulsa «Actualizar lista» para reintentar\./);
});

test('CSS, pdf-viewer, pdf-workflow, project-workflow, transport, and MainActivity implement all parity invariants', () => {
  const css = read(path.join(STATIC, 'project-workflow.css'));
  assert.match(css, /\.app-confirm--plan-delete/);
  assert.match(css, /\.app-confirm-summary/);
  assert.match(css, /\.app-confirm-warning/);

  const viewer = read(path.join(STATIC, 'pdf-viewer.js'));
  assert.match(viewer, /localSource instanceof Uint8Array/);
  assert.match(viewer, /localSource\.slice\(\)/);
  assert.match(viewer, /await localSource\.arrayBuffer\(\)/);
  assert.match(viewer, /console\.warn\('\[Visor PDF\]/);
  assert.match(viewer, /if\(!sourceUrl\) throw _;/);

  const pdfWf = read(path.join(STATIC, 'pdf-workflow.js'));
  assert.match(pdfWf, /pickerKind:\s*'pdf-import'/);
  assert.match(pdfWf, /application\/pdf/);
  assert.match(pdfWf, /async function readPdfBytes\(file\)/);
  assert.match(pdfWf, /imported\._localSourceFile = pdfBytes;/);
  assert.match(pdfWf, /openPlan\(imported, currentRevision, \{ versionChecked: true \}\)/);
  assert.match(pdfWf, /trackImportedPlan\?\.\(imported\)/);
  assert.match(pdfWf, /preloadedBytes = await readPdfBytes\(file\);/);
  assert.match(pdfWf, /async restorePicker\(_context, file\)/);
  assert.match(pdfWf, /if \(keyA && keyB && keyA !== keyB\) return;/);
  assert.match(pdfWf, /if \(origA && origB && origA !== origB\) return;/);

  const projWf = read(path.join(STATIC, 'project-workflow.js'));
  assert.match(projWf, /window\.confirmPlanDeletion/);
  assert.match(projWf, /hasDuplicateTitle/);
  assert.match(projWf, /active\.plan\.cloud_status === 'error' \? 'Error al subir a la nube'/);
  assert.match(projWf, /Este plano ya no existe en la nube y se retiró de la lista\./);
  assert.match(projWf, /function trackImportedPlan\(plan\)/);
  assert.match(projWf, /showingLibrary \? 2500 : \(window\.planosNative \? 45000 : 15000\)/);
  assert.match(projWf, /if \(showingLibrary && refreshCloud && Date\.now\(\) - cloudCheckedAt >= 2500\) showCloudProjects\(\{ quiet: true, modal: true \}\);/);
  assert.match(projWf, /previousCloudStatus !== 'synced' && currentSaved\.cloud_status === 'synced'/);
  assert.match(projWf, /action: 'synced'/);
  assert.match(projWf, /if \(nativeResult\?\.pending\) return false;/);
  assert.match(projWf, /context\.pickerKind === 'pdf-import'/);
  assert.match(projWf, /clear-picked-file/);

  assert.match(pdfWf, /action: 'created', cloud_key: imported\.cloud_key \|\| ''/);

  const inboxJs = read(path.join(STATIC, 'maintenance-inbox.js'));
  assert.match(inboxJs, /window\.setInterval\(refreshInbox, 4000\);/);

  const inboxKt = read(path.join(ROOT, 'android/app/src/main/java/cl/planos/local/InboxWorker.kt'));
  assert.match(inboxKt, /internal fun pollNow\(/);
  assert.match(inboxKt, /ListenableWorker\.Result/);

  const transport = read(path.join(ROOT, 'web/native/transport.js'));
  assert.match(transport, /\/__picked_file\//);

  const kt = read(path.join(ROOT, 'android/app/src/main/java/cl/planos/local/MainActivity.kt'));
  assert.match(kt, /\/__picked_file\//);
  assert.match(kt, /clear-picked-file/);
  assert.match(kt, /awaitingPickerResult/);
  assert.match(kt, /shouldInterceptRequest error:/);
  assert.match(kt, /startForegroundInboxPolling\(\)/);
  assert.match(kt, /override fun onPause\(\)/);
  assert.match(kt, /stopForegroundInboxPolling\(\)/);
  assert.equal(kt.includes('Base64.encodeToString'), false);
});

test('Android Excel picker recovery never jumps to main menu and enters real button placement mode', () => {
  const kt = read(path.join(ROOT, 'android/app/src/main/java/cl/planos/local/MainActivity.kt'));
  const rpgStart = kt.indexOf('override fun onRenderProcessGone');
  const rpgSlice = kt.slice(rpgStart, kt.indexOf('web.webChromeClient', rpgStart));
  assert.match(rpgSlice, /if \(waitingForFilePicker \|\| fileCallback != null\)/);
  assert.match(rpgSlice, /fileCallback = null/);
  assert.match(rpgSlice, /awaitingPickerResult = true/);
  assert.match(rpgSlice, /pickerRecreated = true/);
  assert.match(kt, /outState\.putBoolean\("awaiting-file-picker", fileCallback != null \|\| waitingForFilePicker \|\| awaitingPickerResult\)/);
  const resStart = kt.indexOf('if (request==31)');
  const resSlice = kt.slice(resStart, kt.indexOf('if(request==32', resStart));
  assert.match(resSlice, /pendingPickedFile = info\s+awaitingPickerResult = false/);
  assert.match(resSlice, /pendingPickedFile = JSONObject\(\)\.put\("cancelled", true\)\s+awaitingPickerResult = false/);

  const authJs = read(path.join(STATIC, 'auth.js'));
  assert.match(authJs, /hasPendingPickerRestore/);
  assert.match(authJs, /if \(pendingPickerRestore\)[\s\S]*await pendingPickerRestore/);

  const projWf = read(path.join(STATIC, 'project-workflow.js'));
  assert.match(projWf, /function hasPendingPickerRestore\(\)/);
  assert.match(projWf, /function waitForPickedFileReady\(\)/);
  assert.match(projWf, /if \(nativeResult\?\.pending\)\s*\{\s*await waitForPickedFileReady\(\)/);
  assert.match(projWf, /window\.planExcel\.restorePicker\(context, file, \{ cancelled: Boolean\(nativeResult\?\.cancelled\) \}\)/);

  const planExcel = read(path.join(STATIC, 'plan-excel.js'));
  const restoreStart = planExcel.indexOf('async function restorePicker(');
  const restoreSlice = planExcel.slice(restoreStart, planExcel.indexOf('window.planExcel =', restoreStart));
  assert.match(restoreSlice, /await live\.setMode\('add', chosen\)/);
  assert.match(restoreSlice, /Promise\.race\(\[modalReady, optionsPromise\]\)/);
  assert.match(planExcel, /maintenance: newButtonMaintenance\.readDraft\?\.\(\) \|\| null/);
  assert.match(planExcel, /maintenance_assignment: newButtonAssignment\.readDraft\?\.\(\) \|\| null/);

  const maintJs = read(path.join(STATIC, 'button-maintenance.js'));
  assert.match(maintJs, /readDraft\(\)/);

  const pdfViewer = read(path.join(STATIC, 'pdf-viewer.js'));
  assert.match(pdfViewer, /event\.pointerType === 'touch' \? 14 : 6/);
  const dxfViewer = read(path.join(STATIC, 'dxf-viewer.js'));
  assert.match(dxfViewer, /event\.pointerType === 'touch' \? 14 : 6/);
  const sectorsJs = read(path.join(STATIC, 'plan-sectors.js'));
  assert.match(sectorsJs, /event\.pointerType==='touch'\?14:6/);
});

test('project-workflow.js shows .planproj progress bar on export and uses faster native polling', () => {
  const wf = read(path.join(STATIC, 'project-workflow.js'));
  const css = read(path.join(STATIC, 'project-workflow.css'));
  assert.match(css, /\.plan-export-progress-bar/);
  assert.match(wf, /planExportBar\.id = 'planExportProgressBar'/);
  assert.match(wf, /Actualizando \.planproj…/);
  assert.match(wf, /\.planproj actualizado/);
  assert.match(wf, /await exportProjectWithProgress\(current\.plan\.export_project_url, current\.plan\.name\)/);
  assert.match(wf, /exportProjectWithProgress\(local\.export_url, name\)/);
  assert.match(wf, /const pollDelays = \[250, 400, 650, 950, 1300\];/);
  assert.match(wf, /const activePollDelays = window\.planosNative \? \[150, 200, 300, 400, 500\] : pollDelays;/);
  assert.match(wf, /activePollDelays\[Math\.min\(pollIndex\+\+, activePollDelays\.length - 1\)\]/);
});

test('Android inbox maintenance/repair image picker recovery preserves route, multi-images, form draft, and spare parts', () => {
  const kt = read(path.join(ROOT, 'android/app/src/main/java/cl/planos/local/MainActivity.kt'));
  assert.match(kt, /private fun safeReturnPath\(rawUrl: String\?\)/);
  assert.match(kt, /outState\.putString\("picker-return-path", pickerReturnPath\)/);
  assert.match(kt, /outState\.putString\("picker-context", it\)/);
  assert.match(kt, /val resumeInbox = \(pickerRecreated \|\| awaitingPickerResult \|\| pendingPickedFile != null\) &&\s+pickerReturnPath == "\/notificaciones\/"/);
  assert.match(kt, /resumeInbox -> "\$origin\/notificaciones\/"/);
  assert.match(kt, /val chosenUris = values\?\.take\(5\)\.orEmpty\(\)/);
  assert.match(kt, /payload\.put\("files", validFiles\)/);
  assert.match(kt, /if \(value\.optString\("type"\) == "set-picker-context"\)/);
  assert.match(kt, /val tokens = value\.optJSONArray\("tokens"\)/);
  assert.match(kt, /window\.dispatchEvent\(new Event\('planos-picker-closed'\)\)/);

  const notifJs = read(path.join(ROOT, 'web/native/notifications.js'));
  assert.match(notifJs, /const INBOX_PICKER_KEY = 'planos\.inboxPickerContext\.v1'/);
  assert.match(notifJs, /set-picker-context/);
  assert.match(notifJs, /consume-picked-file/);
  assert.match(notifJs, /clear-picked-file/);
  assert.match(notifJs, /assignFilesToInput/);
  assert.match(notifJs, /new DataTransfer\(\)/);
  assert.match(notifJs, /saveDraftFiles/);
  assert.match(notifJs, /readDraftFiles/);
  assert.match(notifJs, /clearFormDraftFiles/);
  assert.match(notifJs, /spare-parts:restore/);
  assert.match(notifJs, /planos-picked-file-ready/);
  assert.match(notifJs, /planos-picker-closed/);
  assert.match(notifJs, /location\.replace\('\/notificaciones\/'\)/);

  const pickerJs = read(path.join(STATIC, 'spare-part-picker.js'));
  assert.match(pickerJs, /hidden\.dataset\.selectedMeta = JSON\.stringify\(meta\)/);
  assert.match(pickerJs, /document\.addEventListener\('spare-parts:restore'/);
});
