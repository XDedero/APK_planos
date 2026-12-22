import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const STATIC_DIR = path.join(ROOT, 'android/app/src/main/assets/static/mobileApp');

function makeHarness() {
  const byIdMap = new Map();
  const docListeners = new Map();
  let hitTarget = null;

  function createEl(tag, ns = '') {
    const attrs = new Map();
    const classes = new Set();
    const listeners = new Map();
    const dataset = {};
    const style = {};
    const el = {
      tagName: String(tag).toUpperCase(),
      namespaceURI: ns,
      id: '',
      hidden: false,
      disabled: false,
      checked: false,
      value: '',
      textContent: '',
      title: '',
      style,
      dataset,
      children: [],
      parentNode: null,
      clientWidth: 800,
      clientHeight: 600,
      replaceCalls: 0,
      set innerHTML(v) { this._html = v; },
      get innerHTML() { return this._html || ''; },
      set className(val) {
        classes.clear();
        for (const token of String(val || '').split(/\s+/).filter(Boolean)) classes.add(token);
      },
      get className() { return [...classes].join(' '); },
      classList: {
        add(...cs) { cs.forEach(c => classes.add(c)); },
        remove(...cs) { cs.forEach(c => classes.delete(c)); },
        toggle(c, force) {
          const on = force === undefined ? !classes.has(c) : Boolean(force);
          if (on) classes.add(c); else classes.delete(c);
          return on;
        },
        contains(c) { return classes.has(c); },
      },
      setAttribute(k, v) {
        attrs.set(k, String(v));
        if (k === 'class') el.className = v;
        if (k.startsWith('data-')) {
          const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
          dataset[camel] = String(v);
        }
      },
      getAttribute(k) { return k === 'class' ? el.className : (attrs.get(k) ?? null); },
      append(...nodes) {
        for (const n of nodes) {
          if (!n) continue;
          if (n.tagName === 'FRAG') {
            el.append(...n.children);
            continue;
          }
          n.parentNode = el;
          el.children.push(n);
        }
      },
      insertBefore(node, ref) {
        node.parentNode = el;
        const idx = el.children.indexOf(ref);
        if (idx >= 0) el.children.splice(idx, 0, node);
        else el.children.push(node);
      },
      replaceChildren(...nodes) {
        el.replaceCalls += 1;
        for (const child of el.children) child.parentNode = null;
        el.children = [];
        el.append(...nodes);
      },
      remove() {
        const idx = el.parentNode?.children.indexOf(el) ?? -1;
        if (idx >= 0) el.parentNode.children.splice(idx, 1);
        el.parentNode = null;
      },
      contains(other) {
        let cur = other;
        while (cur) {
          if (cur === el) return true;
          cur = cur.parentNode;
        }
        return false;
      },
      closest(selector) {
        const parts = selector.split(',').map(s => s.trim()).filter(Boolean);
        let cur = el;
        while (cur) {
          for (const sel of parts) {
            if (sel.startsWith('.') && cur.classList?.contains(sel.slice(1))) return cur;
            if (sel.startsWith('#') && cur.id === sel.slice(1)) return cur;
          }
          cur = cur.parentNode;
        }
        return null;
      },
      querySelectorAll(selector) {
        const parts = selector.split(',').map(s => s.trim()).filter(Boolean);
        const out = [];
        const walk = (node) => {
          for (const child of node.children || []) {
            for (const sel of parts) {
              if (sel.startsWith('.') && child.classList?.contains(sel.slice(1))) { out.push(child); break; }
              if (sel.startsWith('#') && child.id === sel.slice(1)) { out.push(child); break; }
              if (sel === 'li' && child.tagName === 'LI') { out.push(child); break; }
            }
            walk(child);
          }
        };
        walk(el);
        return out;
      },
      querySelector(selector) {
        if (selector === '.sector-editor-dock-header') {
          if (!el._dockHeader) { el._dockHeader = createEl('div'); el._dockHeader.className = 'sector-editor-dock-header'; el.append(el._dockHeader); }
          return el._dockHeader;
        }
        return el.querySelectorAll(selector)[0] || null;
      },
      addEventListener(type, fn) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(fn);
      },
      removeEventListener() {},
      dispatchEvent(evt) {
        evt.target ??= el;
        evt.currentTarget = el;
        evt.preventDefault ??= () => {};
        evt.stopImmediatePropagation ??= () => {};
        let cur = evt.target;
        const chain = [];
        while (cur) { chain.push(cur); cur = cur.parentNode; }
        for (const node of chain) {
          for (const fn of (node === el ? listeners.get(evt.type) : node._listeners?.get(evt.type)) || []) {
            fn(evt);
          }
        }
        return true;
      },
      click() {
        el.dispatchEvent({ type: 'click', target: el, preventDefault() {} });
      },
      focus() {},
      hasPointerCapture() { return false; },
      releasePointerCapture() {},
      setPointerCapture() {},
      getBoundingClientRect() { return { left: 0, top: 0, width: 800, height: 600 }; },
      getScreenCTM() { return { a: 1, b: 0, inverse() { return this; } }; },
      _listeners: listeners,
    };
    return el;
  }

  function ensureById(id, tag = 'div') {
    if (!byIdMap.has(id)) {
      const el = createEl(tag);
      el.id = id;
      byIdMap.set(id, el);
    }
    return byIdMap.get(id);
  }

  for (const id of [
    'pdfSectorActions', 'cadSectorActions', 'fullscreenPlanMenu', 'fullscreenEditSectors',
    'btnPdfCreateSector', 'btnCadCreateSector', 'fullscreenCreateSector',
    'btnPdfSectors', 'btnCadSectors', 'fullscreenSectors', 'btnPdfEditSectors', 'btnCadEditSectors',
    'btnSectorSave', 'btnSectorCancel', 'btnSectorUndoPoint', 'btnSectorPaint', 'btnSectorTransform',
    'btnSectorDockToggle', 'sectorEditorDockBody', 'sectorPolygonTools', 'btnSectorEditVertices', 'btnSectorPolygonTransform',
    'btnSectorUndo', 'sectorBrushWidth', 'sectorEditShape', 'sectorEditColor', 'sectorKeepRatio',
    'sectorEditingName', 'sectorBrushTools', 'sectorFigureTools', 'sectorEditShapeField', 'sectorDrawingHint',
    'btnPlanFullscreenMenu', 'btnStartSectorDrawing', 'btnCreatePlanSector', 'btnSectorBack',
    'planSectorRows', 'planSectorMembers', 'sectorName', 'sectorShape', 'sectorColor', 'sectorPalette',
    'planSectorsModalTitle', 'planSectorSettingsTitle',
  ]) {
    ensureById(id);
  }

  const frame = createEl('div');
  frame.className = 'plan-view-frame';
  const viewport = createEl('div');
  viewport.className = 'pdf-plan-viewport';
  frame.append(viewport);

  const sandbox = {
    console, Math, Map, Set, JSON, Date, Number, String, Boolean, Array, Object,
    DOMPoint: class { constructor(x, y) { this.x = x; this.y = y; } matrixTransform() { return this; } },
    Element: Object,
    Event: function (t) { return { type: t }; },
    AbortController: class { constructor() { this.signal = {}; } abort() {} },
    ResizeObserver: class { observe() {} disconnect() {} },
    defaultPlanButtonColor: '#2563eb',
    innerWidth: 1280, innerHeight: 900,
    addEventListener() {},
    appState: { user: { id: 1, username: 'tester' } },
    bootstrap: { Modal: class { show() {} hide() {} } },
    csrfToken: () => 'tok',
    getComputedStyle: () => ({ getPropertyValue: () => '' }),
    requestAnimationFrame: () => 0,
    cancelAnimationFrame: () => {},
    setTimeout, clearTimeout,
    document: {
      body: createEl('body'),
      getElementById: (id) => ensureById(id),
      createElement: (tag) => createEl(tag),
      createElementNS: (ns, tag) => createEl(tag, ns),
      createDocumentFragment: () => createEl('frag'),
      elementFromPoint: () => hitTarget,
      addEventListener(type, fn) {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(fn);
      },
    },
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(path.join(STATIC_DIR, 'pdf-viewer.js'), 'utf8'), sandbox);
  vm.runInContext(fs.readFileSync(path.join(STATIC_DIR, 'dxf-viewer.js'), 'utf8'), sandbox);
  vm.runInContext(fs.readFileSync(path.join(STATIC_DIR, 'sector-geometry.js'), 'utf8'), sandbox);

  return {
    sandbox, frame, viewport, docListeners, createEl,
    setHitTarget: (target) => { hitTarget = target; },
    mountSectors: () => vm.runInContext(fs.readFileSync(path.join(STATIC_DIR, 'plan-sectors.js'), 'utf8'), sandbox),
  };
}

test('APK PDF legend suppresses default labels, toggles with Sectores label, focuses sector, and deselects outside', () => {
  const { sandbox, frame, viewport, docListeners, setHitTarget, mountSectors } = makeHarness();
  const viewer = new sandbox.window.PdfPlanViewer(viewport);
  viewer.page = {};
  viewer.pageNumber = 1;
  viewer.baseViewport = { width: 1000, height: 500 };
  viewer.scale = viewer.fitScale();
  let stageChanges = 0;
  let renderSchedules = 0;
  viewer.scheduleRender = () => { renderSchedules += 1; };
  viewport.addEventListener('plan-view-changed', () => { stageChanges += 1; });

  const plan = {
    id: 77,
    pages: [{ width: 1000, height: 500 }],
    markers: [],
    permissions: { can_edit_sectors: false, can_create_sectors: false },
    sectors: [
      { id: 's1', page: 1, name: 'Sala Calderas', color: '#22c55e', shape: 'rectangle', x: 250, y: 150, width: 120, height: 80, rotation: 0 },
      { id: 's2', page: 1, name: 'Tablero Norte', color: '#3b82f6', shape: 'circle', x: 750, y: 360, width: 80, height: 80, rotation: 25 },
    ],
  };
  const context = { kind: 'pdf', plan, viewport, viewer, setMode: async () => {}, isBusy: () => false };
  sandbox.window.projectWorkspace = { active: context, update() {}, dirty() {} };
  mountSectors();

  const layer = viewport.querySelector('.plan-sectors-layer');
  const legend = frame.querySelector('.plan-sector-legend');
  const title = legend.querySelector('.plan-sector-legend-title');
  const toggle = legend.querySelector('.plan-sector-legend-toggle');
  const legendList = legend.querySelector('.plan-sector-legend-list');
  const items = legend.querySelectorAll('.sector-legend-item');

  assert.ok(layer);
  assert.ok(legend && !legend.hidden);
  assert.equal(title.textContent, 'Sectores');
  assert.equal(title.hidden, false);
  assert.equal(toggle.textContent, '−');
  assert.equal(toggle.getAttribute('aria-expanded'), 'true');
  assert.equal(legend.querySelectorAll('li').length, 2);
  assert.equal(layer.querySelectorAll('.sector-label').length, 0);

  const svgCallsBefore = layer.replaceCalls;
  const legendCallsBefore = legendList.replaceCalls;
  sandbox.window.planSectors.render(context);
  viewport.dispatchEvent({ type: 'plan-view-changed' });
  assert.equal(layer.replaceCalls, svgCallsBefore);
  assert.equal(legendList.replaceCalls, legendCallsBefore);

  // Minimize and maximize keeping "Sectores" visible in both states
  toggle.click();
  assert.equal(legend.classList.contains('is-collapsed'), true);
  assert.equal(legendList.hidden, true);
  assert.equal(title.hidden, false);
  assert.equal(title.textContent, 'Sectores');
  assert.equal(toggle.textContent, '+');
  assert.equal(toggle.getAttribute('aria-expanded'), 'false');
  assert.equal(layer.replaceCalls, svgCallsBefore);
  toggle.click();
  assert.equal(legend.classList.contains('is-collapsed'), false);
  assert.equal(legendList.hidden, false);
  assert.equal(title.hidden, false);
  assert.equal(title.textContent, 'Sectores');
  assert.equal(toggle.textContent, '−');

  // Selecting label focuses sector, frames it, shows only its label, and avoids layer rebuild
  const fitScale = viewer.fitScale();
  stageChanges = 0;
  renderSchedules = 0;
  items[0].click();
  assert.equal(layer.replaceCalls, svgCallsBefore);
  assert.equal(items[0].classList.contains('is-selected'), true);
  assert.equal(items[0].getAttribute('aria-selected'), 'true');
  assert.equal(layer.querySelectorAll('.sector-legend-frame').length, 1);
  assert.equal(layer.querySelectorAll('.sector-label').length, 1);
  assert.equal(layer.querySelector('.sector-label').textContent, 'Sala Calderas');
  assert.ok(viewer.scale >= fitScale * 1.34 && viewer.scale <= fitScale * 2.51);
  assert.equal(stageChanges, 1);
  assert.equal(renderSchedules, 1);

  // Switching to second label replaces highlight in O(1)
  items[1].click();
  assert.equal(items[0].classList.contains('is-selected'), false);
  assert.equal(items[1].classList.contains('is-selected'), true);
  assert.equal(layer.querySelectorAll('.sector-label').length, 1);
  assert.equal(layer.querySelector('.sector-label').textContent, 'Tablero Norte');

  // Pan drag preserves selection; clean tap outside deselects
  const fireDoc = (type, evt) => { for (const fn of docListeners.get(type) || []) fn(evt); };
  setHitTarget(viewport);
  fireDoc('pointerdown', { button: 0, isPrimary: true, pointerId: 1, clientX: 200, clientY: 200, pointerType: 'touch', target: viewport });
  fireDoc('pointermove', { pointerId: 1, clientX: 230, clientY: 225 });
  fireDoc('pointerup', { pointerId: 1, clientX: 230, clientY: 225, target: viewport });
  assert.equal(layer.querySelectorAll('.sector-label').length, 1);

  fireDoc('pointerdown', { button: 0, isPrimary: true, pointerId: 2, clientX: 300, clientY: 300, pointerType: 'touch', target: viewport });
  fireDoc('pointerup', { pointerId: 2, clientX: 301, clientY: 301, target: viewport });
  assert.equal(items[1].classList.contains('is-selected'), false);
  assert.equal(items[1].getAttribute('aria-selected'), 'false');
  assert.equal(layer.querySelectorAll('.sector-legend-frame').length, 0);
  assert.equal(layer.querySelectorAll('.sector-label').length, 0);
});

test('APK DXF legend also zooms cleanly, avoids zoom redraws, and hides labels by default', () => {
  const { sandbox, frame, viewport, docListeners, createEl, setHitTarget, mountSectors } = makeHarness();
  const viewer = new sandbox.window.DxfViewer(viewport);
  viewer.svg = createEl('svg', 'http://www.w3.org/2000/svg');
  viewer.motorLayer = createEl('g', 'http://www.w3.org/2000/svg');
  viewer.svg.append(viewer.motorLayer);
  viewport.append(viewer.svg);
  viewer.initial = { x: 0, y: 0, width: 1000, height: 500 };
  viewer.view = { ...viewer.initial };

  const plan = {
    id: 88,
    motors: [],
    permissions: { can_edit_sectors: false, can_create_sectors: false },
    sectors: [
      { id: 'd1', page: 1, name: 'Patio Oeste', color: '#eab308', shape: 'square', x: 200, y: 200, width: 100, height: 100, rotation: 0 },
    ],
  };
  const context = { kind: 'dxf', plan, viewport, viewer, setMode: async () => {}, isBusy: () => false };
  sandbox.window.projectWorkspace = { active: context, update() {}, dirty() {} };
  mountSectors();

  const layer = viewer.svg.querySelector('.plan-sectors-layer');
  const legend = frame.querySelector('.plan-sector-legend');
  const item = legend.querySelector('.sector-legend-item');
  assert.equal(layer.querySelectorAll('.sector-label').length, 0);

  const svgCallsBefore = layer.replaceCalls;
  item.click();
  assert.equal(layer.replaceCalls, svgCallsBefore, 'DXF zoom update via plan-view-changed must not rebuild sectors SVG');
  assert.equal(layer.querySelectorAll('.sector-legend-frame').length, 1);
  assert.equal(layer.querySelectorAll('.sector-label').length, 1);
  assert.equal(layer.querySelector('.sector-label').textContent, 'Patio Oeste');
  assert.ok(viewer.view.width < viewer.initial.width, 'DXF viewBox width shrinks on sector focus zoom');

  const fireDoc = (type, evt) => { for (const fn of docListeners.get(type) || []) fn(evt); };
  setHitTarget(viewport);
  fireDoc('pointerdown', { button: 0, isPrimary: true, pointerId: 3, clientX: 50, clientY: 50, pointerType: 'mouse', target: viewport });
  fireDoc('pointerup', { pointerId: 3, clientX: 50, clientY: 50, target: viewport });
  assert.equal(layer.querySelectorAll('.sector-label').length, 0);
  assert.equal(layer.querySelectorAll('.sector-legend-frame').length, 0);
});

test('plan-sectors.css contains overflow and adds vertical scrollbar for sector legend box', () => {
  const css = fs.readFileSync(path.join(STATIC_DIR, 'plan-sectors.css'), 'utf8');
  const rule = (selector) => {
    const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const match = css.match(new RegExp(`^${escaped}\\s*\\{([^}]*)\\}`, 'm'));
    assert.ok(match, `Missing CSS rule for ${selector}`);
    return match[1];
  };

  const legend = rule('.plan-sector-legend');
  assert.match(legend, /display:\s*flex/);
  assert.match(legend, /flex-direction:\s*column/);
  assert.match(legend, /box-sizing:\s*border-box/);
  assert.match(legend, /max-width:\s*min\(240px,\s*55%,\s*calc\(100%\s*-\s*20px\)\)/);
  assert.match(legend, /max-height:\s*min\(36%,\s*calc\(100%\s*-\s*20px\)\)/);
  assert.match(legend, /overflow:\s*hidden/);

  assert.match(rule('.plan-sector-legend-header'), /flex:\s*0 0 auto/);
  assert.match(rule('.plan-sector-legend-toggle'), /flex-shrink:\s*0/);

  const list = rule('.plan-sector-legend-list');
  assert.match(list, /display:\s*flex/);
  assert.match(list, /flex-direction:\s*column/);
  assert.match(list, /flex:\s*1 1 auto/);
  assert.match(list, /min-height:\s*0/);
  assert.match(list, /min-width:\s*0/);
  assert.match(list, /overflow-y:\s*auto/);
  assert.match(list, /overflow-x:\s*hidden/);
  assert.match(list, /overscroll-behavior:\s*contain/);
  assert.match(list, /scrollbar-width:\s*thin/);
  assert.match(css, /\.plan-sector-legend-list::-webkit-scrollbar\s*\{\s*width:\s*6px;\s*\}/);

  assert.match(rule('.plan-sector-legend-list > .sector-row'), /min-width:\s*0/);
  assert.match(rule('.plan-sector-legend-list > .sector-row'), /flex-shrink:\s*0/);
  assert.match(rule('.sector-legend-item'), /min-width:\s*0/);
  assert.match(rule('.sector-legend-name'), /min-width:\s*0/);
});

test('plan-sectors.js and sector-geometry.js enforce 8-point polygons (b01c2da)', () => {
  const sectorsSrc = fs.readFileSync(path.join(STATIC_DIR, 'plan-sectors.js'), 'utf8');
  assert.ok(sectorsSrc.includes('<option value="polygon">Polígono de ocho puntos</option>'));
  assert.ok(sectorsSrc.includes('if(points.length!==8) return null;'));
  assert.ok(sectorsSrc.includes("points.length===8?'polygon':'polyline'"));
  assert.ok(sectorsSrc.includes('Marca ocho puntos en orden sobre el contorno del sector. ${count} de 8 puntos.'));
  assert.ok(sectorsSrc.includes('8 de 8 puntos. Guarda el sector para confirmar el contorno.'));
  assert.ok(sectorsSrc.includes('points.length===8||saving'));
  assert.equal(sectorsSrc.includes('Polígono de seis puntos'), false);
  assert.equal(sectorsSrc.includes('de 6 puntos'), false);

  const geomSrc = fs.readFileSync(path.join(STATIC_DIR, 'sector-geometry.js'), 'utf8');
  const geomSandbox = { window: {}, Math, Number, Array, Object };
  vm.runInNewContext(geomSrc, geomSandbox);
  const { simplePolygon, containsPoint, transform } = geomSandbox.window.SectorGeometry;

  const points = [[-0.5, -0.5], [0.5, -0.5], [0.5, -0.1], [0.25, -0.1], [0.25, 0], [0, 0], [0, 0.5], [-0.5, 0.5]];
  const polygon = { id: 'p8', shape: 'polygon', page: 1, x: 500, y: 500, width: 200, height: 200, rotation: 37, points };
  const at = (u, v, page = 1) => {
    const [x, y] = transform(polygon, [u, v]);
    return { x, y, page };
  };
  assert.equal(simplePolygon(points), true);
  assert.equal(simplePolygon([0, 2, 1, 4, 3, 6, 5, 7].map((index) => points[index])), false);
  assert.equal(containsPoint(polygon, at(-0.25, 0.25)), true);
  assert.equal(containsPoint(polygon, at(0.25, 0.25)), false);
  assert.equal(containsPoint(polygon, at(-0.25, 0.25, 2)), false);

  // Legacy 6-point polygons remain geometrically readable for existing saved sectors.
  const legacyPoints = [[-0.5, -0.5], [0.5, -0.5], [0.5, 0], [0, 0], [0, 0.5], [-0.5, 0.5]];
  assert.equal(simplePolygon(legacyPoints), true);
  assert.equal(containsPoint({ ...polygon, points: legacyPoints }, at(-0.25, 0.25)), true);
});
