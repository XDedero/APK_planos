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
  const windowObj = {
    fetch: async (url) => {
      if (url === '/api/native/copies/') {
        return {
          ok: true,
          json: async () => ({
            plans: [
              { plan_id: 1, kind: 'pdf', cloud_key: 'key_a', cloud_origin: 'orig_a', clear_url: '/clear/1' },
              { plan_id: 2, kind: 'pdf', cloud_key: 'key_b', cloud_origin: 'orig_b', clear_url: '/clear/2' },
            ],
          }),
        };
      }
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

  const removed = await purgeByTombstones([{ cloud_key: 'key_a', cloud_origin: 'orig_a' }]);
  assert.equal(removed, 1);
  assert.deepEqual(cleared, ['/clear/1']);
  assert.ok(events.some(e => e.type === 'pwa-downloads-changed'));

  notifyCatalogChanged({ action: 'deleted', cloud_key: 'key_b' });
  assert.ok(events.some(e => e.type === 'pwa-catalog-changed' && e.detail.cloud_key === 'key_b'));
});

test('CSS, pdf-viewer, pdf-workflow, project-workflow, transport, and MainActivity implement all parity invariants', () => {
  const css = read(path.join(STATIC, 'project-workflow.css'));
  assert.match(css, /\.app-confirm--plan-delete/);
  assert.match(css, /\.app-confirm-summary/);
  assert.match(css, /\.app-confirm-warning/);

  const viewer = read(path.join(STATIC, 'pdf-viewer.js'));
  assert.match(viewer, /await localSource\.arrayBuffer\(\)/);
  assert.match(viewer, /if\(!sourceUrl\) throw _;/);

  const pdfWf = read(path.join(STATIC, 'pdf-workflow.js'));
  assert.match(pdfWf, /pickerKind:\s*'pdf-import'/);
  assert.match(pdfWf, /application\/pdf/);
  assert.match(pdfWf, /async restorePicker\(_context, file\)/);
  assert.match(pdfWf, /if \(keyA && keyB && keyA !== keyB\) return;/);
  assert.match(pdfWf, /if \(origA && origB && origA !== origB\) return;/);

  const projWf = read(path.join(STATIC, 'project-workflow.js'));
  assert.match(projWf, /window\.confirmPlanDeletion/);
  assert.match(projWf, /hasDuplicateTitle/);
  assert.match(projWf, /showingLibrary \? 4000 : \(window\.planosNative \? 45000 : 15000\)/);
  assert.match(projWf, /if \(showingLibrary && refreshCloud && Date\.now\(\) - cloudCheckedAt >= 3500\) showCloudProjects\(\{ quiet: true, modal: true \}\);/);
  assert.match(projWf, /if \(nativeResult\?\.pending\) return false;/);
  assert.match(projWf, /context\.pickerKind === 'pdf-import'/);
  assert.match(projWf, /clear-picked-file/);

  const transport = read(path.join(ROOT, 'web/native/transport.js'));
  assert.match(transport, /\/__picked_file\//);

  const kt = read(path.join(ROOT, 'android/app/src/main/java/cl/planos/local/MainActivity.kt'));
  assert.match(kt, /\/__picked_file\//);
  assert.match(kt, /clear-picked-file/);
  assert.match(kt, /awaitingPickerResult/);
  assert.equal(kt.includes('Base64.encodeToString'), false);
});
