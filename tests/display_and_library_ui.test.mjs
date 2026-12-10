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
  const ctx = {
    document: { createElement: (tag) => (dockEl = makeEl(tag)) },
    window: {},
    Number,
    String,
    Math,
  };
  vm.runInNewContext(displaySrc, ctx);
  assert.equal(ctx.window.planDisplay.flush(), true);

  const viewport = makeEl('div');
  ctx.window.planDisplay.render({ plan: { id: 1 }, viewport }, { buttonId: 10 });
  assert.equal(dockEl.hidden, false);
  const slider = dockEl.querySelector('input');
  slider.value = '40';
  slider.listeners.input();
  assert.equal(viewport.style.getProperty('--plan-annotation-opacity'), '0.4');
});

test('project-workflow.js deduplicates cloud, local, and device rows without duplicating renamed UUID entries', () => {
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
  ];
  const deviceRows = [
    { kind: 'pdf', plan_id: 1, name: 'Plano A local', cloud_key: 'uuid-key-1', cloud_origin: 'drv-1', date: '2026-12-10T09:00:00Z' },
    { kind: 'pdf', plan_id: 50, name: 'Local sin nube', cloud_key: 'local-only-1', cloud_origin: '', date: '2026-12-10T08:00:00Z' },
    { kind: 'pdf', plan_id: 50, name: 'Local sin nube dup', cloud_key: 'local-only-1', cloud_origin: '', date: '2026-12-10T07:00:00Z' },
  ];
  const libCtx = {
    cloudRows,
    localRows,
    deviceRows,
    ownHistory: false,
    matchesDevice: (copy, device) => copy.kind === device.kind && (copy.plan_id === device.plan_id || (copy.cloud_key && copy.cloud_key === device.cloud_key)),
    byId: (id) => ({ value: id === 'savedDeviceFilter' ? 'all' : id === 'savedCloudOrder' ? 'newest' : '' }),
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
  assert.ok(merged[0].device);
  assert.equal(merged[1].device.plan_id, 50);
});
