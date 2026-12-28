import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const STATIC_DIR = path.join(ROOT, 'android/app/src/main/assets/static/mobileApp');
const TEMPLATE_PATH = path.join(ROOT, 'python/mobileApp/templates/mobileApp/index.html');

const read = (filePath) => fs.readFileSync(filePath, 'utf8');

test('SectorGeometry.fromWorldPolygon keeps 7 untouched vertices fixed at 0 and 37 degrees', () => {
  const geomSrc = read(path.join(STATIC_DIR, 'sector-geometry.js'));
  const sandbox = { window: {}, Math, Number, Array, Object };
  vm.runInNewContext(geomSrc, sandbox);
  const { transform, fromWorldPolygon } = sandbox.window.SectorGeometry;

  const baseSector = { id: 'p8', name: 'Zona', shape: 'polygon', page: 1, x: 200, y: 200, width: 200, height: 200, rotation: 0 };
  const points = [[-0.5, -0.5], [0.5, -0.5], [0.5, -0.1], [0.25, -0.1], [0.25, 0], [0, 0], [0, 0.5], [-0.5, 0.5]];

  for (const rotation of [0, 37]) {
    const polygon = { ...baseSector, points, rotation };
    const before = points.map((pt) => transform(polygon, pt));
    const target = [before[2][0] + 35, before[2][1] - 18];
    const nextWorld = before.map((pt, idx) => (idx === 2 ? target : pt));
    const updated = fromWorldPolygon(polygon, nextWorld);

    assert.equal(updated.rotation, 0);
    assert.equal(updated.points.length, 8);
    assert.ok(updated.points.every(([u, v]) => u >= -0.5 && u <= 0.5 && v >= -0.5 && v <= 0.5));
    const after = updated.points.map((pt) => transform(updated, pt));
    for (let i = 0; i < 8; i++) {
      const expected = i === 2 ? target : before[i];
      assert.ok(Math.hypot(after[i][0] - expected[0], after[i][1] - expected[1]) < 1e-9, `vertex ${i} drifted`);
    }
  }
});

test('plan-sectors.js and plan-sectors.css support polygon vertex editing and draggable/minimizable dock', () => {
  const sectorsJs = read(path.join(STATIC_DIR, 'plan-sectors.js'));
  const sectorsCss = read(path.join(STATIC_DIR, 'plan-sectors.css'));

  // Vertex editing hooks and invalid outline
  assert.ok(sectorsJs.includes('id="sectorPolygonTools"'));
  assert.ok(sectorsJs.includes('id="btnSectorEditVertices"'));
  assert.ok(sectorsJs.includes('id="btnSectorPolygonTransform"'));
  assert.ok(sectorsJs.includes('data-sector-vertex'));
  assert.ok(sectorsJs.includes('SectorGeometry.fromWorldPolygon'));
  assert.ok(sectorsJs.includes('sector-polygon-outline'));
  assert.ok(sectorsJs.includes('El contorno se cruza o no encierra un área. Ajusta los puntos antes de guardar.'));
  assert.ok(sectorsJs.includes('polygonTransform:true'));
  assert.match(sectorsCss, /\.sector-vertex-handle\b/);
  assert.match(sectorsCss, /\.sector-polygon-outline\.is-invalid\b/);
  assert.match(sectorsCss, /#sectorPolygonTools\[hidden\]/);

  // Draggable & minimizable dock
  assert.ok(sectorsJs.includes('sector-editor-dock-header'));
  assert.ok(sectorsJs.includes('id="btnSectorDockToggle"'));
  assert.ok(sectorsJs.includes('id="sectorEditorDockBody"'));
  assert.ok(sectorsJs.includes('applyDockPosition'));
  assert.ok(sectorsJs.includes('clampDockPosition'));
  assert.ok(sectorsJs.includes('syncDockCollapsed'));
  assert.ok(sectorsJs.includes("window.addEventListener('resize',clampDockPosition)"));
  assert.match(sectorsCss, /\.sector-editor-dock\.is-collapsed\b/);
  assert.match(sectorsCss, /\.sector-editor-dock\.is-dragging\b/);
  assert.match(sectorsCss, /\.sector-editor-dock-header\b/);
  assert.match(sectorsCss, /\.sector-editor-dock-toggle\b/);
  assert.match(sectorsCss, /\.sector-editor-dock-body\[hidden\]/);

  // DXF support preserved
  assert.ok(sectorsJs.includes('btnCadCreateSector'));
  assert.ok(sectorsJs.includes('btnCadSectors'));
});

test('compact zoom toolbar and centered opacity dock match f730a63 and 9b8fb56 while keeping DXF toolbar', () => {
  const html = read(TEMPLATE_PATH);
  const pdfCss = read(path.join(STATIC_DIR, 'pdf-workflow.css'));
  const projCss = read(path.join(STATIC_DIR, 'project-workflow.css'));

  assert.equal(html.includes('<span class="pdf-control-label">Vista del plano</span>'), false);
  const vpIdx = html.indexOf('id="pdfViewport"');
  const zoomIdx = html.indexOf('id="pdfZoomGroup"');
  assert.ok(vpIdx > 0 && zoomIdx > vpIdx, '#pdfZoomGroup must follow #pdfViewport');
  assert.ok(html.includes('id="dxfViewerSection"'));
  assert.ok(html.includes('id="btnZoomIn"'));
  assert.ok(html.includes('id="btnZoomOut"'));
  assert.ok(html.includes('id="btnFitPlan"'));

  assert.match(pdfCss, /\.pdf-zoom-controls\s*\{\s*display:\s*inline-flex;/);
  assert.match(pdfCss, /\.pdf-zoom-controls\[hidden\]\s*\{\s*display:\s*none;\s*\}/);
  assert.match(projCss, /\.plan-display-dock\s*\{[^}]*justify-content:\s*center;/);
  assert.match(projCss, /\.plan-fullscreen\s+\.plan-display-dock\s*\{[^}]*max-width:\s*min\(440px,\s*calc\(100vw - 1rem\)\);/);
  assert.match(projCss, /@media\(max-width:600px\)\s*\{\s*\.plan-fullscreen\s+\.plan-display-dock\s*\{\s*top:\s*65px;\s*max-width:\s*calc\(100vw - 1rem\);/);
});

test('cloud-only saved plans modal removes device filter/buttons and keeps admin-only delete', () => {
  const html = read(TEMPLATE_PATH);
  const wf = read(path.join(STATIC_DIR, 'project-workflow.js'));

  assert.equal(html.includes('id="savedDeviceFilter"'), false);
  assert.equal(html.includes('value="device"'), false);
  assert.ok(html.includes('class="col-12"'));
  assert.ok(html.includes('id="btnCloudProjects"'));

  assert.equal(wf.includes('savedDeviceFilter'), false);
  assert.equal(wf.includes('Abrir versión de la nube'), false);
  assert.equal(wf.includes('Quitar copia de este dispositivo'), false);
  assert.equal(wf.includes('Quitar copia de esta instalación local'), false);
  const renderLibrarySrc = wf.slice(wf.indexOf('function renderLibrary()'), wf.indexOf('function showSaved('));
  assert.equal(renderLibrarySrc.includes('Guardado en este dispositivo'), false);
  assert.equal(renderLibrarySrc.includes('Sin copia en este dispositivo'), false);
  assert.equal(wf.includes('function readDeviceRows'), false);
  assert.equal(wf.includes('function removeDeviceCopy'), false);

  assert.ok(wf.includes('Sin conexión con la nube. Conéctate para ver los planos guardados en la nube.'));
  assert.ok(wf.includes('Sin conexión con la nube. Conéctate para abrir el plano.'));
  assert.ok(wf.includes('const canDeleteEntry = local'));
  assert.ok(wf.includes('cloud?.can_delete ?? appState.user?.permissions?.can_delete_pdf_plan'));
  assert.ok(wf.includes('cloudLoaded = true;'));
  assert.ok(wf.includes('window.confirmPlanDeletion'));
  assert.ok(wf.includes('purgeByTombstones'));
  assert.ok(wf.includes('showingLibrary ? 2500 : (window.planosNative ? 45000 : 15000)'));
});

test('plan-excel.js, pdf-workflow.js, and plan-workflow.js support color picker, swatches, and minimizable create modal', () => {
  const excelJs = read(path.join(STATIC_DIR, 'plan-excel.js'));
  const pdfJs = read(path.join(STATIC_DIR, 'pdf-workflow.js'));
  const planJs = read(path.join(STATIC_DIR, 'plan-workflow.js'));
  const projJs = read(path.join(STATIC_DIR, 'project-workflow.js'));
  const projCss = read(path.join(STATIC_DIR, 'project-workflow.css'));

  // Color picker & swatches
  assert.ok(excelJs.includes('id="btnPickButtonColor"'));
  assert.ok(excelJs.includes('id="newButtonCopiedColors"'));
  assert.ok(excelJs.includes('reloncavi.planCopiedColors.'));
  assert.ok(excelJs.includes("colorPickBanner.id = 'colorPickBanner'"));
  assert.ok(excelJs.includes('function handlePickedMarker(marker)'));
  assert.ok(excelJs.includes('get pickingColor()'));

  // Minimize & resume pill
  assert.ok(excelJs.includes("minimizeBtn.id = 'btnMinimizeNewButton'"));
  assert.ok(excelJs.includes("resumePill.id = 'newButtonResumePill'"));
  assert.ok(excelJs.includes('id="btnResumeNewButton"'));
  assert.ok(excelJs.includes('id="btnDiscardMinimizedButton"'));
  assert.ok(excelJs.includes("draft?.suspendReason !== 'minimize'"));
  assert.ok(excelJs.includes("newButton?.suspendReason === 'pick-color'"));

  // Android staging & picker restore preserved
  assert.ok(excelJs.includes('startPreStage'));
  assert.ok(excelJs.includes('async function restorePicker('));
  assert.ok(excelJs.includes('const restoring = !copySource && !restore && matchesMinimized(context);'));

  // Workflow hooks
  assert.ok(pdfJs.includes('window.planExcel?.handlePickedMarker?.(marker)'));
  assert.ok(pdfJs.includes('window.planExcel?.clearMinimizedDraft?.()'));
  assert.ok(pdfJs.includes('window.planExcel?.syncResumePill?.()'));
  assert.ok(planJs.includes('window.planExcel?.handlePickedMarker?.(motor)'));
  assert.ok(planJs.includes('window.planExcel?.clearMinimizedDraft?.()'));
  assert.ok(projJs.includes('window.planExcel?.pickingColor'));
  assert.ok(projJs.includes('window.planExcel?.clearMinimizedDraft?.()'));
  assert.ok(projJs.includes('window.planExcel?.syncResumePill?.()'));

  // Styles
  assert.match(projCss, /\.btn-modal-minimize\b/);
  assert.match(projCss, /\.new-button-color-swatch\b/);
  assert.match(projCss, /\.color-pick-banner\b/);
  assert.match(projCss, /\.new-button-resume-pill\b/);
  assert.match(projCss, /\.picking-button-color\b/);
});

function extractFunction(source, signature) {
  const start = source.indexOf(signature);
  assert.ok(start >= 0, `Missing ${signature}`);
  let parenDepth = 0;
  let bodySearch = start;
  for (let i = start; i < source.length; i++) {
    if (source[i] === '(') parenDepth++;
    else if (source[i] === ')') {
      parenDepth--;
      if (parenDepth === 0) {
        bodySearch = i + 1;
        break;
      }
    }
  }
  let depth = 0;
  let started = false;
  for (let i = bodySearch; i < source.length; i++) {
    if (source[i] === '{') {
      depth++;
      started = true;
    } else if (source[i] === '}') {
      depth--;
      if (started && depth === 0) return source.slice(start, i + 1);
    }
  }
  throw new Error(`Unclosed function ${signature}`);
}

test('pdf-workflow sorts button list numerically ascending, supports search + category filter, omits sheet name, and preserves DXF sidebar (3608e0e)', () => {
  const pdfJs = read(path.join(STATIC_DIR, 'pdf-workflow.js'));
  const pdfCss = read(path.join(STATIC_DIR, 'pdf-workflow.css'));
  const projJs = read(path.join(STATIC_DIR, 'project-workflow.js'));
  const projCss = read(path.join(STATIC_DIR, 'project-workflow.css'));
  const html = read(TEMPLATE_PATH);

  // HTML + CSS parity
  assert.ok(html.includes('id="pdfMarkerFilters"'));
  assert.ok(html.includes('id="pdfMarkerSearch"'));
  assert.ok(html.includes('id="pdfMarkerCategoryFilter"'));
  assert.match(pdfCss, /\.pdf-marker-filters\b/);
  assert.match(pdfCss, /\.pdf-marker-item-name\b/);
  assert.match(pdfCss, /\.pdf-marker-item-category\b/);
  assert.match(projCss, /clamp\(156px,\s*25%,\s*260px\)/);
  assert.match(projCss, /\.plan-button-sidebar \.pdf-marker-filters\[hidden\]/);
  assert.match(projCss, /\.plan-button-sidebar :is\(\.pdf-marker-list, \.motor-list\)/);

  // APK-specific guards: filters mounted only for PDF (never stolen by DXF) and preserved across samePdf live reloads
  const mountFn = extractFunction(projJs, 'function mountButtonList(');
  assert.ok(mountFn.includes("const filters = kind === 'pdf' ? byId('pdfMarkerFilters') : null;"));
  assert.ok(mountFn.includes('if (filters) filters.hidden = collapsed;'));
  assert.ok(mountFn.includes('if (filters) sidebar.firstElementChild.append(filters);'));
  assert.ok(pdfJs.includes('if (!samePdf) resetMarkerFilters();'));
  assert.ok(pdfJs.includes("event.key === 'Escape' && markerSearch.value"));
  assert.ok(pdfJs.includes('event.stopPropagation();'));

  // Simplified row rendering omits sheet names
  const renderSrc = extractFunction(pdfJs, 'function renderMarkerList(');
  assert.doesNotMatch(renderSrc, /Sin hoja/);
  assert.doesNotMatch(renderSrc, /sheet_name/);
  assert.doesNotMatch(renderSrc, /source_sheet/);
  assert.match(renderSrc, /pdf-marker-item-category/);
  assert.match(renderSrc, /No se encontraron botones con ese filtro\./);

  // VM functional check for sorting, accent-insensitive search, and category matching
  const normSrc = extractFunction(pdfJs, 'function normalizeSearchText(');
  const parseSrc = extractFunction(pdfJs, 'function parseNumericLabel(');
  const compareSrc = extractFunction(pdfJs, 'function compareMarkers(');
  const matchCatSrc = extractFunction(pdfJs, 'function markerMatchesCategory(');
  const ctx = { Number, String };
  vm.runInNewContext(`${normSrc}\n${parseSrc}\n${compareSrc}\n${matchCatSrc}`, ctx);

  const sample = [
    { id: 1, label: '30', category_id: 10, category_name: 'Motores' },
    { id: 2, label: '', category_id: null, category_name: '' },
    { id: 3, label: 'Bomba 10', category_id: 10, category_name: 'Motores' },
    { id: 4, label: '48', category_id: 20, category_name: 'Válvulas' },
    { id: 5, label: '24', category_id: 10, category_name: 'Motores' },
    { id: 6, label: 'Bomba 2', category_id: null, category_name: 'Válvulas' },
    { id: 7, label: '100', category_id: 10, category_name: 'Motores' },
    { id: 8, label: '5', category_id: 20, category_name: 'Válvulas' },
    { id: 9, label: '24,5', category_id: 20, category_name: 'Válvulas' },
    { id: 10, label: '', category_id: null, category_name: '' },
  ];

  const sorted = [...sample].sort(ctx.compareMarkers).map((m) => `${m.id}:${m.label}`);
  assert.deepEqual(sorted, [
    '8:5',
    '5:24',
    '9:24,5',
    '1:30',
    '4:48',
    '7:100',
    '6:Bomba 2',
    '3:Bomba 10',
    '2:',
    '10:',
  ]);

  assert.equal(ctx.normalizeSearchText('  Válvulas  '), 'valvulas');
  assert.equal(ctx.markerMatchesCategory(sample[0], '10'), true);
  assert.equal(ctx.markerMatchesCategory(sample[0], '20'), false);
  assert.equal(ctx.markerMatchesCategory(sample[1], '__none__'), true);
  assert.equal(ctx.markerMatchesCategory(sample[5], '__none__'), false);
  assert.equal(ctx.markerMatchesCategory(sample[5], 'name:valvulas'), true);
});

test('unused Excel sheets and PDF listing buttons are removed while DXF, planExcel internals, and pollDelays remain (84bc112)', () => {
  const html = read(TEMPLATE_PATH);
  const excelJs = read(path.join(STATIC_DIR, 'plan-excel.js'));
  const projJs = read(path.join(STATIC_DIR, 'project-workflow.js'));

  for (const forbidden of ['btnPdfAssignListing', 'btnPdfOpenListing', 'fullscreenOpenListing', 'btnPdfWorkbookSheets', 'Ver hojas de Excel']) {
    assert.equal(html.includes(forbidden), false, `${forbidden} must not be in index.html`);
    assert.equal(excelJs.includes(forbidden), false, `${forbidden} must not be in plan-excel.js`);
    assert.equal(projJs.includes(forbidden), false, `${forbidden} must not be in project-workflow.js`);
  }
  assert.equal(projJs.includes('data-project-action="assign-listing"'), false);
  assert.equal(projJs.includes('data-project-action="open-listing"'), false);
  assert.ok(projJs.includes('const pollDelays = [250, 400, 650, 950, 1300];'));
  assert.ok(excelJs.includes("document.getElementById(context.kind === 'pdf' ? 'btnPdfExportProject' : 'btnCadAssignListing')"));
  // DXF controls and internal window.planExcel methods stay intact
  assert.ok(html.includes('id="btnCadAssignListing"'));
  assert.ok(html.includes('id="btnCadOpenListing"'));
  for (const fn of ['manage', 'assign', 'listings', 'openListings', 'newButtonOptions', 'restorePicker']) {
    assert.ok(excelJs.includes(fn), `plan-excel.js must retain ${fn}`);
  }
});

test('listSaved statusOnly never overwrites global can_delete_pdf_plan with false or null (53ed86d)', async () => {
  const wfSrc = read(path.join(STATIC_DIR, 'project-workflow.js'));
  const helperSrc = extractFunction(wfSrc, 'async function isOpenPlanProtectedFromDeletion(');
  const listStart = wfSrc.indexOf('async function listSaved({ quiet = false, statusOnly = false } = {}) {');
  assert.ok(listStart >= 0, 'listSaved should exist');
  const bodyStart = wfSrc.indexOf(') {', listStart) + 2;
  let depth = 0;
  let listEnd = -1;
  for (let i = bodyStart - 1; i < wfSrc.length; i++) {
    if (wfSrc[i] === '{') depth++;
    else if (wfSrc[i] === '}') {
      depth--;
      if (depth === 0) { listEnd = i + 1; break; }
    }
  }
  const listSavedSrc = wfSrc.slice(listStart, listEnd);
  const syncFnSrc = extractFunction(wfSrc, 'function syncUserDeletePermission(');

  async function run({ statusOnly, response }) {
    const appState = { user: { id: 1, permissions: { can_delete_plan: true, can_delete_pdf_plan: true } } };
    const active = {
      kind: 'pdf',
      plan: { id: 10, original_plan_id: 10, saved_at: '2026-12-27T10:00:00Z', permissions: { can_delete_plan: true, can_delete_pdf_plan: true }, markers: [] },
      refresh() {},
    };
    const badge = { textContent: '' };
    const ctx = {
      appState,
      active,
      saving: false,
      ownHistory: false,
      libraryRequestVersion: 0,
      libraryLoading: false,
      librarySignature: null,
      localRows: [],
      cloudRows: [],
      serverCloudMode: true,
      cloudLoaded: false,
      cloudFailed: false,
      window: { pdfWorkflow: { currentPlan: active.plan, permissionsChanged() {} }, relOffline: {} },
      byId: (id) => (id === 'savedCountBadge' ? badge : { textContent: '', classList: { contains: () => false } }),
      request: async () => response,
      applyCloudState: () => {},
      update: () => {},
      renderLibrary: () => {},
      renderUploadProgress: () => {},
      libraryRows: () => [],
      isBusy: () => false,
      status: () => {},
      URLSearchParams, Array, Set, String, Boolean, Object, Date, Promise,
    };
    vm.runInNewContext(`${syncFnSrc}\n${helperSrc}\n${listSavedSrc}`, ctx);
    await ctx.listSaved({ quiet: true, statusOnly });
    return { appState, active };
  }

  for (const badVal of [null, false]) {
    const res = await run({
      statusOnly: true,
      response: { plans: [], cached: [], availability: {}, can_delete_plans: badVal },
    });
    assert.equal(res.appState.user.permissions.can_delete_pdf_plan, true);
    assert.equal(res.active.plan.permissions.can_delete_pdf_plan, true);
  }

  const revoked = await run({
    statusOnly: true,
    response: {
      plans: [{ kind: 'pdf', plan_id: 10, date: '2026-12-27T10:05:00Z', cloud_status: 'synced', permissions: { can_delete_plan: false, can_delete_pdf_plan: false } }],
      cached: [], availability: {}, can_delete_plans: null,
    },
  });
  assert.equal(revoked.appState.user.permissions.can_delete_pdf_plan, false);
  assert.equal(revoked.active.plan.permissions.can_delete_pdf_plan, false);

  const fullSync = await run({
    statusOnly: false,
    response: { plans: [], cached: [], availability: {}, can_delete_plans: false },
  });
  assert.equal(fullSync.appState.user.permissions.can_delete_pdf_plan, false);
});
