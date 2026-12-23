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

test('plan-display.js removes button resize control and keeps opacity only', () => {
  const displaySrc = fs.readFileSync(path.join(staticDir, 'plan-display.js'), 'utf8');
  assert.equal(displaySrc.includes('Tamaño del botón'), false);
  assert.equal(displaySrc.includes('plan-size-control'), false);
  assert.ok(displaySrc.includes('planAnnotationOpacity'));

  const makeEl = (tag) => {
    const props = {};
    const classes = new Set();
    return {
      tagName: tag,
      hidden: false,
      innerHTML: '',
      value: '100',
      className: '',
      listeners: {},
      style: { setProperty(k, v) { props[k] = v; }, getProperty: (k) => props[k] },
      classList: { toggle(cls, force) { if (force) classes.add(cls); else classes.delete(cls); }, has: (c) => classes.has(c) },
      closest() { return null; },
      after() {},
      addEventListener(name, fn) { this.listeners[name] = fn; },
      querySelector(sel) {
        if (sel === 'input') return this._input || (this._input = makeEl('input'));
        if (sel === 'output') return this._output || (this._output = makeEl('output'));
        return null;
      },
    };
  };

  let dockEl = null;
  const zoomGroup = makeEl('div');
  zoomGroup.id = 'pdfZoomGroup';
  zoomGroup.parentElement = null;
  const ctx = {
    document: {
      createElement: (tag) => {
        const el = makeEl(tag);
        el.prepend = (child) => { child.parentElement = el; el._prepended = child; };
        dockEl = el;
        return el;
      },
      getElementById: (id) => (id === 'pdfZoomGroup' ? zoomGroup : null),
    },
    window: {},
    Number,
    String,
    Math,
  };
  vm.runInNewContext(displaySrc, ctx);
  assert.equal(ctx.window.planDisplay.flush(), true);

  const viewport = makeEl('div');
  ctx.window.planDisplay.render({ kind: 'pdf', plan: { id: 1 }, viewport }, { buttonId: 10 });
  assert.equal(dockEl.hidden, false);
  assert.equal(zoomGroup.hidden, false);
  assert.equal(dockEl._prepended, zoomGroup);
  const slider = dockEl.querySelector('input');
  slider.value = '40';
  slider.listeners.input();
  assert.equal(viewport.style.getProperty('--plan-annotation-opacity'), '0.4');

  // DXF plans keep their own zoom controls; PDF zoom group stays hidden.
  ctx.window.planDisplay.render({ kind: 'dxf', plan: { id: 2 }, viewport }, { buttonId: 11 });
  assert.equal(dockEl.hidden, false);
  assert.equal(zoomGroup.hidden, true);

  // Clearing context hides both dock and PDF zoom group.
  ctx.window.planDisplay.render(null);
  assert.equal(dockEl.hidden, true);
  assert.equal(zoomGroup.hidden, true);
});

test('project-workflow.js deduplicates cloud and local rows and hides stale or device-only entries once cloud loads', () => {
  const wfSrc = fs.readFileSync(path.join(staticDir, 'project-workflow.js'), 'utf8');
  const cssSrc = fs.readFileSync(path.join(staticDir, 'project-workflow.css'), 'utf8');
  assert.equal(wfSrc.includes('plan-size-control'), false);
  assert.equal(cssSrc.includes('plan-size-control'), false);
  assert.ok(wfSrc.includes('reloncavi.cloudRows.'));

  const libSrc = extractFunction(wfSrc, 'function libraryRows()');
  const cloudRows = [
    { id: 'drv-1', name: 'Plano A Nuevo.pdf', title: 'Plano A Nuevo', date: '2026-12-10T10:00:00Z', cloud_key: 'uuid-key-1' },
    { id: 'drv-1-old', name: 'Plano A Antiguo.pdf', title: 'Plano A Antiguo', date: '2026-12-09T10:00:00Z', cloud_key: 'uuid-key-1' },
  ];
  const localRows = [
    { kind: 'pdf', plan_id: 1, name: 'Plano A local', cloud_key: 'uuid-key-1', cloud_origin: 'drv-1', date: '2026-12-10T09:00:00Z' },
    { kind: 'pdf', plan_id: 2, name: 'Plano A segunda copia', cloud_key: 'uuid-key-1', cloud_origin: '', date: '2026-12-10T09:30:00Z' },
    { kind: 'pdf', plan_id: 3, name: 'Plano obsoleto', cloud_key: 'stale-1', cloud_origin: 'drv-stale', cloud_status: 'synced', date: '2026-12-10T08:30:00Z' },
    { kind: 'pdf', plan_id: 4, name: 'Plano subiendo', cloud_key: 'uploading-1', cloud_origin: '', cloud_status: 'pending', date: '2026-12-10T09:45:00Z' },
  ];
  const deviceRows = [
    { kind: 'pdf', plan_id: 50, name: 'Solo dispositivo', cloud_key: 'local-only-1', cloud_origin: '', date: '2026-12-10T08:00:00Z' },
  ];
  const libCtx = {
    cloudRows,
    localRows,
    deviceRows,
    ownHistory: false,
    cloudLoaded: true,
    cloudFailed: false,
    serverCloudMode: true,
    byId: (id) => ({ value: id === 'savedCloudOrder' ? 'newest' : '' }),
    Intl,
    Date,
    Number,
    Boolean,
    Set,
  };
  vm.runInNewContext(libSrc, libCtx);
  const merged = libCtx.libraryRows();
  assert.equal(merged.length, 2);
  assert.equal(merged[0].cloud.id, 'drv-1');
  assert.equal(merged[0].copies.length, 2);
  assert.equal(merged[1].name, 'Plano subiendo');
  assert.equal(merged.some((item) => item.name === 'Plano obsoleto'), false);
  assert.equal(merged.some((item) => item.name === 'Solo dispositivo'), false);

  // While cloud is still loading (or failed in cloud mode), deleted/synced local ghosts must NOT flash.
  libCtx.cloudRows = [];
  libCtx.cloudLoaded = false;
  libCtx.cloudFailed = false;
  const awaitingRows = libCtx.libraryRows();
  assert.deepEqual(Array.from(awaitingRows, (item) => item.name), ['Plano subiendo']);

  libCtx.cloudFailed = true;
  libCtx.serverCloudMode = true;
  const failedCloudRows = libCtx.libraryRows();
  assert.deepEqual(Array.from(failedCloudRows, (item) => item.name), ['Plano subiendo']);
});
