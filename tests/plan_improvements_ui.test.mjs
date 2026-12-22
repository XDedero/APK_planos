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
  assert.ok(wf.includes('showingLibrary ? 4000 : (window.planosNative ? 45000 : 15000)'));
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
