import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const staticDir = path.join(root, 'android/app/src/main/assets/static/mobileApp');

function extractFunction(src, header) {
  const start = src.indexOf(header);
  assert.ok(start >= 0, `${header} should exist`);
  let depth = 0;
  let opened = false;
  for (let i = start; i < src.length; i++) {
    if (src[i] === '{') {
      depth++;
      opened = true;
    } else if (src[i] === '}' && opened) {
      depth--;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error(`Unclosed function: ${header}`);
}

test('pdf-workflow.js markerWorkbook and plan-workflow.js motorWorkbook build fallback workbook metadata URLs', () => {
  const pdfSrc = fs.readFileSync(path.join(staticDir, 'pdf-workflow.js'), 'utf8');
  const planSrc = fs.readFileSync(path.join(staticDir, 'plan-workflow.js'), 'utf8');

  const markerFnSrc = extractFunction(pdfSrc, 'function markerWorkbook(marker, targetPlan = plan)');
  const markerCtx = { plan: null, URLSearchParams };
  vm.runInNewContext(markerFnSrc, markerCtx);

  const directWb = { id: 9, preferred_sheet: 'Direct' };
  assert.deepEqual(structuredClone(markerCtx.markerWorkbook({ workbook: directWb })), directWb);
  assert.equal(markerCtx.markerWorkbook({ sheet_name: 'M1' }, { workbook: {} }), null);
  assert.deepEqual(
    structuredClone(markerCtx.markerWorkbook(
      { sheet_name: 'Hoja Motor' },
      { workbook: { id: 42, metadata_url: '/api/pdf/workbooks/42/metadata/?foo=bar' } },
    )),
    {
      id: 42,
      preferred_sheet: 'Hoja Motor',
      context: 'motor',
      metadata_url: '/api/pdf/workbooks/42/metadata/?sheet=Hoja+Motor&context=motor',
    },
  );

  const motorFnSrc = extractFunction(planSrc, 'function motorWorkbook(motor, targetPlan = appState.currentPlan)');
  const motorCtx = { appState: { currentPlan: null }, URLSearchParams };
  vm.runInNewContext(motorFnSrc, motorCtx);

  const directExcel = { id: 12, preferred_sheet: 'MotorDirect' };
  assert.deepEqual(structuredClone(motorCtx.motorWorkbook({ excel: directExcel })), directExcel);
  assert.equal(motorCtx.motorWorkbook({ source_sheet: '' }, { workbook: { id: 12 } }), null);
  assert.deepEqual(
    structuredClone(motorCtx.motorWorkbook(
      { source_sheet: 'Motor 3' },
      { workbook: { id: 77 } },
    )),
    {
      id: 77,
      preferred_sheet: 'Motor 3',
      context: 'motor',
      metadata_url: '/api/pdf/workbooks/77/metadata/?sheet=Motor+3&context=motor',
    },
  );
});

test('button-details.js afterClose handles hidden, closing, and transitioning modal states cleanly', async () => {
  const src = fs.readFileSync(path.join(staticDir, 'button-details.js'), 'utf8');
  const afterCloseSrc = extractFunction(src, 'function afterClose(action)');

  const listeners = new Map();
  let hideCalls = 0;
  const ctx = {
    closingForAction: false,
    pendingAction: null,
    modal: {
      _isShown: false,
      _isTransitioning: false,
      hide() { hideCalls++; },
    },
    dialog: {
      classList: { contains: () => false },
      addEventListener(name, fn) { listeners.set(name, fn); },
      removeEventListener(name) { listeners.delete(name); },
    },
    queueMicrotask,
  };
  vm.runInNewContext(afterCloseSrc, ctx);

  let ran = 0;
  ctx.afterClose(() => { ran++; });
  assert.equal(ran, 1);
  assert.equal(ctx.closingForAction, false);
  assert.equal(hideCalls, 0);

  ctx.modal._isShown = true;
  ctx.modal._isTransitioning = true;
  const firstAction = () => { ran += 10; };
  const secondAction = () => { ran += 100; };
  ctx.afterClose(firstAction);
  assert.equal(ctx.closingForAction, true);
  assert.equal(ctx.pendingAction, firstAction);
  assert.equal(hideCalls, 0);

  ctx.afterClose(secondAction);
  assert.equal(ctx.pendingAction, secondAction);

  const shownListener = listeners.get('shown.bs.modal');
  assert.equal(typeof shownListener, 'function');
  ctx.modal._isTransitioning = false;
  shownListener();
  assert.equal(hideCalls, 1);
});

test('workbook-editor.js seedInitialTile and ensureSheetLayout populate tile cache and handle errors', async () => {
  const src = fs.readFileSync(path.join(staticDir, 'workbook-editor.js'), 'utf8');
  const seedSrc = extractFunction(src, 'seedInitialTile(tile)');
  const ensureSrc = extractFunction(src, 'async ensureSheetLayout(name)');

  const editor = vm.runInNewContext(`({
    epoch: 1,
    visible: true,
    tiles: new Map(),
    statusCalls: [],
    busyCalls: [],
    metadata: {
      id: 15,
      metadata_url: '/api/pdf/workbooks/15/metadata/?foo=bar',
      sheets: [
        { name: 'Hoja1', layout_pending: true, rows: 10, columns: 5 },
        { name: 'Hoja2', layout_pending: true, rows: 0, columns: 0 },
      ],
    },
    tileInfo(row, col, sheet) {
      const startRow = Math.floor((row - 1) / 50) * 50 + 1;
      const startCol = Math.floor((col - 1) / 26) * 26 + 1;
      return { key: sheet + ':' + startRow + ':' + startCol, startRow, startCol };
    },
    setBusy(v) { this.busyCalls.push(v); },
    setStatus(msg, tone = '') { this.statusCalls.push({ msg, tone }); },
    async request(url) {
      if (url.includes('Hoja2')) throw new Error('network down');
      return {
        sheet: { name: 'Hoja1', layout_pending: false, rows: 120, columns: 30, layout: {} },
        initial_tile: { sheet: 'Hoja1', row: 1, col: 1, cells: [{ row: 2, col: 3, value: 'OK' }] },
      };
    },
    ${seedSrc},
    ${ensureSrc},
  })`, { URLSearchParams, Map, Array, Math });

  const ok = await editor.ensureSheetLayout('Hoja1');
  assert.equal(ok, true);
  assert.equal(editor.metadata.sheets[0].layout_pending, false);
  assert.equal(editor.metadata.sheets[0].rows, 120);
  assert.equal(editor.tiles.get('Hoja1:1:1').get('2:3').value, 'OK');
  assert.deepEqual(structuredClone(editor.busyCalls), [true, false]);

  // Mismatched initial tile coordinates are ignored
  editor.seedInitialTile({ sheet: 'Hoja1', row: 2, col: 2, cells: [{ row: 2, col: 2, value: 'SKIP' }] });
  assert.equal(editor.tiles.get('Hoja1:1:1').get('2:2'), undefined);

  const errOk = await editor.ensureSheetLayout('Hoja2');
  assert.equal(errOk, true);
  assert.equal(editor.metadata.sheets[1].layout_pending, false);
  assert.equal(editor.metadata.sheets[1].rows, 100);
  assert.equal(editor.metadata.sheets[1].columns, 26);
  assert.equal(editor.statusCalls.at(-1).tone, 'error');
});

test('button-details.js disables auto-save while editing maintenance and inbox scripts check data-review-item', () => {
  const detailsSrc = fs.readFileSync(path.join(staticDir, 'button-details.js'), 'utf8');
  assert.match(detailsSrc, /dialog\.addEventListener\('change',[\s\S]*current\.mode !== 'maintenance' && isLiveAutoSave\(\)/);
  assert.match(detailsSrc, /context\.repeatSave = false;[\s\S]*if \(nextFinish \|\| \(context\.mode !== 'maintenance' && isLiveAutoSave\(\)\)\)/);

  const inboxSrc = fs.readFileSync(path.join(staticDir, 'maintenance-inbox.js'), 'utf8');
  assert.match(inboxSrc, /root\.querySelector\('\[data-review-item\]'\)/);
  assert.match(inboxSrc, /const hasVisibleItems = \(\) => Boolean\(firstVisible\(\) \|\| body\.querySelector\('\[data-review-item\]'\)\)/);

  const nativeNotifSrc = fs.readFileSync(path.join(root, 'web/native/notifications.js'), 'utf8');
  assert.match(nativeNotifSrc, /querySelector\('\[data-review-item\]'\)/);
});
