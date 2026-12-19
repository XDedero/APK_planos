"""Verify mandatory auto-save parity: non-blocking logout flush, zero draft/sync UI, and #inboxPanel."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import mimetypes
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))


def run_runtime_checks():
    from android_runtime import engine

    with tempfile.TemporaryDirectory(prefix='planos-parity-smoke-', ignore_cleanup_errors=True) as directory:
        engine.initialize(directory, json.dumps({'apiBase': 'https://test.supabase.co/functions/v1/mobile-api'}))
        from android_runtime.models import PendingOperation
        from pypdf import PdfWriter

        def call(url, body=None, multipart=None):
            req = {'url': url, 'method': 'POST' if body is not None or multipart is not None else 'GET',
                   'headers': {'Content-Type': 'application/json'}}
            if body is not None:
                req['body'] = json.dumps(body)
            if multipart is not None:
                req['multipart'] = multipart
            res = json.loads(engine.dispatch(json.dumps(req)))
            body_out = json.loads(res['text']) if 'application/json' in res['headers'].get('Content-Type', '') else res['text']
            return res['status'], body_out

        st_init, _ = call('/')
        assert st_init == 200

        identity = {
            'principal_id': 'parity-admin-1',
            'company_id': '5ce63a52-107b-44b6-a986-925d9e02ad24',
            'username': 'company_owner',
            'rut': '12345678-5',
            'first_name': 'Prueba',
            'last_name': 'Parity',
            'role': 'administrator',
            'primary_administrator': True,
            'company_name': 'Empresa Parity',
            'base_color': '#0f5c4d',
        }
        with patch('android_runtime.engine.secret_store'), \
                patch('android_runtime.cloud.request', return_value={
                    'user': identity, 'access_token': 'token-parity', 'offline_until': time.time() + 86400,
                }):
            st, session = call('/api/auth/login/', {'username': '12345678-5', 'password': 'x'})
        assert st == 200 and session.get('user'), (st, session)

        # Verify / and /administracion/ include #inboxPanel and omit manual-save/draft controls
        st_home, home_html = call('/')
        assert st_home == 200
        for token in ('id="inboxPanel"', 'data-open-inbox', 'maintenance-inbox.css', 'maintenance-inbox.js',
                      'data-sync-url="/notificaciones/sincronizar/"'):
            assert token in home_html, f'Missing {token} in / template'
        for forbidden in ('offline-project-editor.js', 'id="btnPdfSavePlan"', 'id="pdfAutoSaveWrap"',
                          'id="btnCadSavePlan"', 'id="cadAutoSaveWrap"'):
            assert forbidden not in home_html, f'Unexpected {forbidden} in / template'

        st_admin, admin_html = call('/administracion/')
        assert st_admin == 200
        for token in ('id="inboxPanel"', 'data-open-inbox', 'maintenance-inbox.css', 'maintenance-inbox.js', 'spare-parts.css'):
            assert token in admin_html, f'Missing {token} in /administracion/ template'

        st_partial, partial_html = call('/notificaciones/?partial=1')
        assert st_partial == 200
        assert 'data-inbox-content' in partial_html and 'id="inboxList"' in partial_html

        # Import blank PDF -> create marker -> PendingOperation exists
        buf = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=400, height=500)
        writer.write(buf)
        engine.upload_chunk('a' * 32, base64.b64encode(buf.getvalue()).decode())
        st_imp, imported = call('/api/pdf/plans/import/', multipart=[
            {'name': 'file', 'file': 'a' * 32, 'filename': 'parity.pdf', 'type': 'application/pdf'},
        ])
        assert st_imp in (200, 201), (st_imp, imported)
        plan = imported.get('plan', imported)
        assert plan['auto_save'] is True
        st_mk, _ = call(f"/api/pdf/plans/{plan['id']}/markers/", {'page': 1, 'x': 0.5, 'y': 0.5, 'label': 'M1'})
        assert st_mk in (200, 201), st_mk

        st_state, native_state = call('/api/native/state/')
        assert st_state == 200 and native_state['drafts'] == [] and native_state['count'] == 1
        account_dir = engine.active_directory

        # 1a. Offline logout must NOT block with HTTP 409 and must preserve account SQLite queue on disk
        with patch('android_runtime.engine.secret_store'), \
                patch('android_runtime.publication.synchronize', side_effect=RuntimeError('Sin red')) as sync_fail:
            st_out, out_data = call('/api/auth/logout/', {})
        assert sync_fail.called
        assert st_out == 200, f'Expected 200 logout even when flush fails offline, got {st_out}: {out_data}'
        assert out_data.get('user') is None
        assert (account_dir / 'db.sqlite3').is_file()

        # Re-login into the same account preserves queued PendingOperation, then online logout flushes it cleanly
        with patch('android_runtime.engine.secret_store'), \
                patch('android_runtime.cloud.request', return_value={
                    'user': identity, 'access_token': 'token-parity', 'offline_until': time.time() + 86400,
                }):
            st_re, _ = call('/api/auth/login/', {'username': '12345678-5', 'password': 'x'})
        assert st_re == 200
        assert PendingOperation.objects.filter(state='pending').count() == 1

        flush_calls = {'n': 0}

        def flush_and_complete():
            flush_calls['n'] += 1
            PendingOperation.objects.filter(state='pending').update(state='done')
            return {'retry': False, 'syncing': False, 'count': 0}

        with patch('android_runtime.engine.secret_store'), \
                patch('android_runtime.cloud.request', return_value={}), \
                patch('android_runtime.publication.synchronize', side_effect=flush_and_complete):
            st_out2, out_data2 = call('/api/auth/logout/', {})
        assert flush_calls['n'] == 1
        assert st_out2 == 200 and out_data2.get('user') is None


def run_frontend_vm_checks():
    script = r"""
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

function makeDomEnv() {
  const byId = new Map();
  const docListeners = new Map();
  const winListeners = new Map();
  const makeNode = (tag, id = '') => {
    const listeners = new Map();
    const attrs = new Map();
    const classes = new Set();
    const children = [];
    let html = '';
    const el = {
      tagName: String(tag || 'DIV').toUpperCase(),
      id,
      type: '',
      name: '',
      value: '',
      method: '',
      action: 'http://localhost/',
      href: '',
      textContent: '',
      hidden: false,
      disabled: false,
      open: false,
      isConnected: true,
      dataset: {},
      style: {},
      children,
      parentElement: null,
      parentNode: null,
      get firstElementChild() { return children[0] || null; },
      set innerHTML(v) { html = String(v); },
      get innerHTML() { return html; },
      classList: {
        add(...cs) { cs.forEach(c => classes.add(c)); },
        remove(...cs) { cs.forEach(c => classes.delete(c)); },
        toggle(c, f) { const on = f === undefined ? !classes.has(c) : Boolean(f); if (on) classes.add(c); else classes.delete(c); return on; },
        contains(c) { return classes.has(c); },
      },
      setAttribute(k, v) { attrs.set(k, String(v)); },
      getAttribute(k) { return attrs.get(k); },
      hasAttribute(k) { return attrs.has(k); },
      removeAttribute(k) { attrs.delete(k); },
      showModal() { el.open = true; },
      close() {
        const wasOpen = el.open;
        el.open = false;
        if (wasOpen) el.dispatchEvent(new Event('close'));
      },
      focus() {},
      click() {},
      append(...nodes) {
        for (const n of nodes) {
          if (n && typeof n === 'object') { n.parentElement = el; n.parentNode = el; children.push(n); }
        }
      },
      prepend(...nodes) {
        for (const n of nodes.reverse()) {
          if (n && typeof n === 'object') { n.parentElement = el; n.parentNode = el; children.unshift(n); }
        }
      },
      replaceChildren(...nodes) { children.length = 0; el.append(...nodes); },
      replaceWith(next) {
        if (!el.parentNode) return;
        const idx = el.parentNode.children.indexOf(el);
        if (idx >= 0) { next.parentNode = el.parentNode; next.parentElement = el.parentElement; el.parentNode.children.splice(idx, 1, next); }
      },
      before() {},
      after() {},
      remove() {
        if (!el.parentNode) return;
        const idx = el.parentNode.children.indexOf(el);
        if (idx >= 0) el.parentNode.children.splice(idx, 1);
        el.parentNode = null;
      },
      contains(other) { return other === el || children.some(c => c.contains?.(other)); },
      matches() { return false; },
      closest() { return null; },
      querySelector(sel) {
        if (sel.startsWith('#')) return byId.get(sel.slice(1)) || null;
        return el._queries?.get(sel) || children.find(c => c.hasAttribute?.(sel.replace(/[\[\]]/g, ''))) || null;
      },
      querySelectorAll(sel) { return el._queriesAll?.get(sel) || []; },
      addEventListener(t, fn) { if (!listeners.has(t)) listeners.set(t, []); listeners.get(t).push(fn); },
      removeEventListener(t, fn) { const arr = listeners.get(t); if (arr) listeners.set(t, arr.filter(x => x !== fn)); },
      dispatchEvent(evt) { for (const fn of listeners.get(evt.type) || []) fn(evt); return true; },
    };
    if (id) byId.set(id, el);
    return el;
  };
  return { byId, docListeners, winListeners, makeNode };
}

// 1. offline.js VM check: non-blocking canLogout + zero pending-sync/draft UI + non-blocking _projectDirty update check
{
  const { byId, makeNode } = makeDomEnv();
  const body = makeNode('body');
  const nativeConn = makeNode('p', 'nativeConnection');
  const nativeUpdate = makeNode('button', 'nativeUpdate');
  const nativeUpdateInstall = makeNode('button', 'nativeUpdateInstall');
  const nativeMessage = makeNode('p', 'nativeMessage');
  const bridgeCalls = [];

  class CE extends Event { constructor(t, o = {}) { super(t, o); this.detail = o.detail; } }
  const offlineEnv = {
    console, Map, Set, URL, Event, CustomEvent: CE, Promise, JSON, setInterval, clearInterval,
    document: {
      body,
      hidden: false,
      getElementById: id => byId.get(id) || null,
      createElement: tag => {
        const node = makeNode(tag);
        node._queries = new Map([
          ['.pwa-close', makeNode('button')],
          ['#nativeConnection', nativeConn],
          ['#nativeUpdate', nativeUpdate],
          ['#nativeUpdateInstall', nativeUpdateInstall],
          ['#nativeMessage', nativeMessage],
          ['.native-version-tag', makeNode('span')],
          ['.native-update-btn', makeNode('button')],
        ]);
        return node;
      },
      querySelector: () => null,
    },
    location: { href: 'http://localhost/' },
    navigator: { onLine: true },
    history: { replaceState() {} },
    fetch: async (url) => {
      if (String(url).includes('/api/native/state/')) {
        return { ok: true, json: async () => ({ count: 2, rows: [{ id: '1', kind: 'project', state: 'pending', detail_url: '/d/', name: 'Plano 1' }], drafts: [], syncing: false }) };
      }
      return { ok: true, json: async () => ({}) };
    },
    planosNative: {
      bridge: async (type, payload) => {
        bridgeCalls.push({ type, payload });
        if (type === 'app-version') return { version: '0.2.21' };
        if (type === 'install-update') return { permissionNeeded: false };
        return {};
      },
    },
    projectWorkspace: { active: { plan: { _projectDirty: true }, isBusy: () => false } },
    workbookEditor: { hasUnsavedChanges: false },
    planSectors: { editing: false },
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {},
  };
  offlineEnv.window = offlineEnv;
  vm.createContext(offlineEnv);
  vm.runInContext(fs.readFileSync('web/native/offline.js', 'utf8'), offlineEnv);

  const canOut = await offlineEnv.window.relOffline.canLogout();
  assert.equal(canOut, true, 'canLogout must return true even with queued background operations');

  const panelDialog = body.children.find(c => c.tagName === 'DIALOG');
  assert.ok(panelDialog, 'Native status dialog must exist');
  assert.equal(panelDialog.innerHTML.includes('Sincronizar pendientes'), false);
  assert.equal(panelDialog.innerHTML.includes('nativeSync'), false);
  assert.equal(panelDialog.innerHTML.includes('nativeProjects'), false);

  offlineEnv.window.relPWA.open();
  assert.equal(panelDialog.open, true);
  assert.match(nativeConn.textContent, /automáticamente con la nube/);

  await nativeUpdateInstall.onclick();
  assert.ok(bridgeCalls.some(c => c.type === 'install-update'), 'installUpdate must NOT block on legacy _projectDirty flag');
}

// 2. notifications.js + maintenance-inbox.js VM check: inboxPanel, device binding, lightbox & in-panel refresh
{
  const { byId, docListeners, makeNode } = makeDomEnv();
  class CE extends Event { constructor(t, o = {}) { super(t, o); this.detail = o.detail; } }
  const doc = {
    body: makeNode('body'),
    documentElement: { dataset: { sessionUser: '7' } },
    activeElement: null,
    hidden: false,
    getElementById: id => byId.get(id) || null,
    createElement: tag => {
      const node = makeNode(tag);
      if (tag === 'template') {
        Object.defineProperty(node, 'innerHTML', {
          set(v) {
            node._raw = v;
            node.content = makeNode('fragment');
            const parsed = makeNode('div');
            parsed.dataset = { inboxContent: '', user: '7', revision: v.includes('rev-2') ? 'rev-2' : 'rev-1', canReply: 'true' };
            parsed.htmlText = v;
            node.content._queries = new Map([['[data-inbox-content]', parsed]]);
          },
        });
      }
      if (tag === 'dialog') {
        const caption = makeNode('span');
        const stage = makeNode('div');
        const statusEl = makeNode('p');
        const img = makeNode('img');
        node._queries = new Map([
          ['[data-evidence-caption]', caption],
          ['[data-evidence-stage]', stage],
          ['[data-evidence-status]', statusEl],
          ['[data-evidence-img]', img],
        ]);
      }
      return node;
    },
    querySelector: sel => sel === '[data-open-inbox]' ? opener : null,
    addEventListener: (t, fn) => { if (!docListeners.has(t)) docListeners.set(t, []); docListeners.get(t).push(fn); },
    dispatchEvent: evt => {
      for (const fn of docListeners.get(evt.type) || []) fn(evt);
      return true;
    },
  };
  const panel = makeNode('dialog', 'inboxPanel');
  const inbox = makeNode('main', 'maintenanceInbox');
  inbox.dataset = { changesUrl: '/notificaciones/cambios/', syncUrl: '/notificaciones/sincronizar/' };
  const opener = makeNode('a'); opener.href = 'http://localhost/notificaciones/';
  const inboxBody = makeNode('div');
  const devBtn = makeNode('button'); const devStatus = makeNode('span');
  const devBox = makeNode('div', 'deviceNotifications');
  devBox._queries = new Map([['button', devBtn], ['[role="status"]', devStatus]]);
  const backLink = makeNode('a'); backLink.href = 'http://localhost/';
  const adminLink = makeNode('a');
  const retryBtn = makeNode('button');
  const statusP = makeNode('p');
  const errorP = makeNode('p');
  inbox._queries = new Map([
    ['[data-inbox-body]', inboxBody],
    ['[data-inbox-error]', errorP],
    ['[data-inbox-status]', statusP],
    ['[data-inbox-retry]', retryBtn],
    ['[data-inbox-back]', backLink],
    ['[data-inbox-admin]', adminLink],
    ['#deviceNotifications', devBox],
  ]);

  const fetches = [];
  const notifCalls = [];
  const assignedUrls = [];
  class FakeForm {}
  globalThis.HTMLFormElement = FakeForm;
  const env = {
    console, Map, Set, URL, Event, CustomEvent: CE, Promise, JSON, AbortController,
    HTMLFormElement: FakeForm,
    FormData: class { constructor(f) { this.f = f; } get() { return 'csrf'; } },
    setTimeout, clearTimeout, setInterval: () => 1, clearInterval() {},
    document: doc,
    appState: { user: { id: 7 } },
    navigator: { onLine: true },
    history: { state: null, pushState(s) { this.state = s; }, back() { this.state = null; }, replaceState(s) { this.state = s; } },
    location: { href: 'http://localhost/', origin: 'http://localhost', assign(u) { assignedUrls.push(u); }, replace() {} },
    planosNative: {
      bridge: async (type, payload) => {
        notifCalls.push({ type, payload });
        return { active: true, blocked: false };
      },
    },
    fetch: async (url, opts = {}) => {
      const u = String(url);
      fetches.push({ url: u, method: opts.method || 'GET' });
      if (u.includes('partial=1')) {
        return { ok: true, redirected: false, text: async () => '<div data-inbox-content data-user="7" data-revision="rev-1"></div>' };
      }
      if (u.includes('/notificaciones/sincronizar/')) {
        return { ok: true, json: async () => ({ changed: true, revision: 'rev-2', html: '<div data-inbox-content data-user="7" data-revision="rev-2">updated</div>' }) };
      }
      if (u.includes('/revisar/') || u.includes('/informar/')) {
        return { ok: true, json: async () => ({ url: '/notificaciones/' }) };
      }
      return { ok: true, status: 204, json: async () => ({}) };
    },
    addEventListener() {},
    removeEventListener() {},
    dispatchEvent() {},
  };
  env.window = env;
  vm.createContext(env);
  vm.runInContext(fs.readFileSync('web/native/notifications.js', 'utf8'), env);
  vm.runInContext(fs.readFileSync('android/app/src/main/assets/static/mobileApp/maintenance-inbox.js', 'utf8'), env);

  // Trigger opener click -> opens panel, loads partial + sync, binds #deviceNotifications
  opener.dispatchEvent({ type: 'click', button: 0, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } });
  await new Promise(r => setTimeout(r, 30));
  assert.equal(panel.open, true, 'Clicking [data-open-inbox] must open #inboxPanel');
  assert.ok(notifCalls.some(c => c.type === 'notifications' && c.payload.action === 'state'), 'Initial deviceNotifications binding must run');
  assert.ok(fetches.some(f => f.url.includes('partial=1')), 'Opening #inboxPanel must fetch partial content');
  assert.ok(fetches.some(f => f.url.includes('/notificaciones/sincronizar/')), 'Opening #inboxPanel must sync inbox snapshot');

  // Verify evidence lightbox closes with [data-evidence-close] leaving #inboxPanel untouched
  const clickEvt = {
    defaultPrevented: false, button: 0, preventDefault() { this.defaultPrevented = true; },
    target: {
      closest: sel => sel === 'a[data-evidence-preview]'
        ? { href: 'http://localhost/ev/1.jpg', dataset: { evidenceTitle: 'Foto 1' }, querySelector: () => null, focus() {} }
        : null,
    },
  };
  const lightbox = inbox.children.find(c => c.className === 'evidence-lightbox');
  assert.ok(lightbox, 'Evidence lightbox dialog must be mounted inside #maintenanceInbox');
  assert.ok(lightbox.innerHTML.includes('← Volver') && lightbox.innerHTML.includes('Cerrar imagen'));

  // Simulate opening lightbox + closing it via [data-evidence-close]
  panel.open = true;
  inbox.dispatchEvent({ type: 'click', ...clickEvt });
  assert.equal(lightbox.open, true);
  assert.equal(lightbox._queries.get('[data-evidence-caption]').textContent, 'Foto 1');
  lightbox.dispatchEvent({
    type: 'click',
    target: { closest: sel => sel === '[data-evidence-close]' ? {} : null },
  });
  assert.equal(lightbox.open, false);
  assert.equal(panel.open, true, '#inboxPanel must stay open after closing lightbox');

  // Submit review form inside open #inboxPanel -> must refresh in-place via fetch, NOT location.assign
  const fetchesBefore = fetches.length;
  const fakeForm = new FakeForm();
  fakeForm.method = 'POST';
  fakeForm.action = 'http://localhost/notificaciones/mantenciones/12/revisar/';
  fakeForm.dataset = {};
  fakeForm.querySelector = () => null;
  fakeForm.querySelectorAll = () => [];
  fakeForm.hasAttribute = () => false;
  fakeForm.append = () => {};
  const submitEvt = {
    target: fakeForm,
    submitter: null,
    defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; },
    stopPropagation() {},
  };
  for (const fn of docListeners.get('submit') || []) fn(submitEvt);
  await new Promise(r => setTimeout(r, 40));
  assert.equal(assignedUrls.length, 0, 'Submitting inside open #inboxPanel must refresh panel in-place instead of navigating away');
  assert.ok(fetches.slice(fetchesBefore).some(f => f.url.includes('partial=1')), 'planos-inbox-refresh must reload panel content');

  // Verify submitting inside <dialog class="repair-dialog"> closes modal, resets form, and refreshes inbox with ignoreWriting
  const modalDlg = makeNode('dialog');
  modalDlg.id = 'report-77';
  modalDlg.open = true;
  let modalResetCount = 0;
  let modalClosedCount = 0;
  const origClose = modalDlg.close.bind(modalDlg);
  modalDlg.close = () => { modalClosedCount += 1; origClose(); };
  const repairDetails = makeNode('details');
  repairDetails.open = true;
  const repairForm = new FakeForm();
  repairForm.method = 'POST';
  repairForm.action = 'http://localhost/notificaciones/arreglos/11111111-1111-4111-8111-111111111111/informar/';
  repairForm.dataset = {};
  repairForm.querySelector = () => null;
  repairForm.querySelectorAll = () => [];
  repairForm.hasAttribute = () => false;
  repairForm.append = () => {};
  repairForm.reset = () => { modalResetCount += 1; };
  repairForm.closest = sel => sel === 'dialog' ? modalDlg : (sel === 'details' ? repairDetails : null);
  inboxBody._queriesAll = new Map([['dialog[open]', [modalDlg]], ['details[open]', [repairDetails]]]);
  const fetchesBeforeModal = fetches.length;
  for (const fn of docListeners.get('submit') || []) fn({
    target: repairForm, submitter: null, defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; }, stopPropagation() {},
  });
  await new Promise(r => setTimeout(r, 40));
  assert.equal(modalDlg.open, false, 'Submitting inside repair dialog must close dialog');
  assert.equal(modalClosedCount >= 1, true);
  assert.equal(repairDetails.open, false, 'Submitting inside details must close details');
  assert.equal(modalResetCount, 1, 'Submitting must reset form');
  assert.ok(fetches.slice(fetchesBeforeModal).some(f => f.url.includes('partial=1')), 'Inbox must refresh even when dialog was open');
  inboxBody._queriesAll = new Map();

  // Verify submit error unlocks submitting flag so user can retry
  const badForm = new FakeForm();
  badForm.method = 'POST';
  badForm.action = 'http://localhost/notificaciones/mantenciones/12/revisar/';
  badForm.dataset = {};
  badForm.querySelector = () => null;
  badForm.querySelectorAll = () => [];
  badForm.hasAttribute = () => false;
  badForm.append = () => {};
  const origFetch = env.fetch;
  env.fetch = async (url, opts) => {
    if (String(url).includes('/revisar/')) return { ok: false, status: 400, json: async () => ({ error: 'Error de validación' }) };
    return origFetch(url, opts);
  };
  for (const fn of docListeners.get('submit') || []) fn({
    target: badForm, submitter: null, defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; }, stopPropagation() {},
  });
  await new Promise(r => setTimeout(r, 30));
  env.fetch = origFetch;
  const fetchesAfterErr = fetches.length;
  doc.dispatchEvent(new CE('planos-inbox-refresh'));
  await new Promise(r => setTimeout(r, 30));
  assert.ok(fetches.slice(fetchesAfterErr).some(f => f.url.includes('partial=1')), 'After submit error, submitting must be unlocked');

  // Verify cold offline/error sync shows error + Retry even when navigator.onLine is false
  const coldEnv = {
    ...env,
    navigator: { onLine: false },
    history: { state: null, pushState(s) { this.state = s; }, back() { this.state = null; }, replaceState(s) { this.state = s; } },
  };
  const emptyNode = makeNode('p');
  emptyNode.dataset = { inboxEmpty: '' };
  emptyNode.textContent = 'Cargando notificaciones…';
  emptyNode.hasAttribute = a => a === 'data-inbox-empty';
  const coldPartial = makeNode('div');
  coldPartial.dataset = { inboxContent: '', user: '7', revision: '', canReply: 'true', cached: '0' };
  coldPartial.children.push(emptyNode);
  coldPartial._queries = new Map([['[data-inbox-empty]', emptyNode]]);
  const cById = new Map();
  const cBody = makeNode('div');
  const cStatus = makeNode('p');
  const cRetry = makeNode('button');
  const cError = makeNode('p');
  const cOpener = makeNode('a'); cOpener.href = 'http://localhost/notificaciones/';
  const cPanel = makeNode('dialog', 'inboxPanel'); cById.set('inboxPanel', cPanel);
  const cInbox = makeNode('main', 'maintenanceInbox'); cById.set('maintenanceInbox', cInbox);
  cInbox.dataset = { changesUrl: '/notificaciones/cambios/', syncUrl: '/notificaciones/sincronizar/' };
  cInbox._queries = new Map([
    ['[data-inbox-body]', cBody],
    ['[data-inbox-error]', cError],
    ['[data-inbox-status]', cStatus],
    ['[data-inbox-retry]', cRetry],
    ['[data-inbox-back]', makeNode('a')],
    ['[data-inbox-admin]', makeNode('a')],
  ]);
  let recoverCloud = false;
  const cDoc = {
    ...doc,
    getElementById: id => cById.get(id) || null,
    querySelector: sel => sel === '[data-open-inbox]' ? cOpener : null,
    createElement: tag => {
      const node = doc.createElement(tag);
      if (tag === 'template') {
        Object.defineProperty(node, 'innerHTML', {
          set(v) {
            node._raw = v;
            node.content = makeNode('fragment');
            const chosen = v.includes('cold-ph') ? coldPartial : Object.assign(makeNode('div'), {
              dataset: { inboxContent: '', user: '7', revision: 'rev-recovered', canReply: 'true', cached: '1' },
            });
            node.content._queries = new Map([['[data-inbox-content]', chosen]]);
          },
        });
      }
      return node;
    },
  };
  coldEnv.document = cDoc;
  coldEnv.fetch = async (url) => {
    if (String(url).includes('partial=1')) {
      return { ok: true, redirected: false, text: async () => 'cold-ph' };
    }
    if (!recoverCloud) {
      return { ok: true, json: async () => ({ changed: false, offline: true, error: 'Sin conexión con la nube.' }) };
    }
    return { ok: true, json: async () => ({ changed: true, revision: 'rev-recovered', html: 'recovered' }) };
  };
  coldEnv.window = coldEnv;
  vm.createContext(coldEnv);
  vm.runInContext(fs.readFileSync('android/app/src/main/assets/static/mobileApp/maintenance-inbox.js', 'utf8'), coldEnv);

  // Trigger pointerenter right before click -> must still handle failure cleanly and never freeze on placeholder
  cOpener.dispatchEvent({ type: 'pointerenter' });
  cOpener.dispatchEvent({ type: 'click', button: 0, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } });
  await new Promise(r => setTimeout(r, 40));
  assert.equal(cPanel.open, true);
  assert.equal(cStatus.textContent, 'Sin conexión con la nube.');
  assert.equal(cRetry.hidden, false, 'Retry button must become visible on offline/cloud error');
  assert.equal(emptyNode.textContent.includes('Cargando notificaciones'), false, 'Cold placeholder must not remain stuck');

  recoverCloud = true;
  cRetry.dispatchEvent({ type: 'click' });
  await new Promise(r => setTimeout(r, 40));
  assert.equal(cRetry.hidden, true, 'Successful retry must hide retry button and apply synced inbox');
  assert.equal(cBody.firstElementChild.dataset.revision, 'rev-recovered');
}

console.log('[OK] mandatory_autosave_parity_smoke JS VM checks passed');
"""
    proc = subprocess.run(
        ['node', '--input-type=module', '-e', script],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise AssertionError(f'Parity JS VM check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}')
    print(proc.stdout.strip())


def run_browser_e2e_checks():
    from android_runtime import engine
    from android_runtime.models import PendingOperation
    from playwright.sync_api import sync_playwright
    from pypdf import PdfWriter

    with tempfile.TemporaryDirectory(prefix='planos-parity-e2e-', ignore_cleanup_errors=True) as directory:
        cfg = json.loads((ROOT / 'web/app-config.json').read_text(encoding='utf-8'))
        cfg['automaticSync'] = False
        engine.initialize(directory, json.dumps(cfg))

        identity = {
            'principal_id': 'e2e-admin-1',
            'company_id': '5ce63a52-107b-44b6-a986-925d9e02ad24',
            'username': 'company_owner',
            'rut': '12345678-5',
            'first_name': 'Prueba',
            'last_name': 'Chrome',
            'role': 'administrator',
            'primary_administrator': True,
            'company_name': 'Empresa Chrome',
            'base_color': '#0f5c4d',
        }
        inbox_payload = {
            'revision': 'rev-e2e-1',
            'items': [{
                'pk': 41,
                'kind': 'defect',
                'day': '2026-12-18',
                'button_name': 'Bomba E2E',
                'can_dismiss': True,
                'message': 'Revisar fuga E2E.',
            }, {
                'pk': 42,
                'kind': 'repair',
                'day': '2026-12-19',
                'repair_id': '22222222-2222-4222-8222-222222222222',
                'button_name': 'Bomba E2E',
                'plan_name': 'Plano E2E',
                'message': 'Reparar sello.',
                'can_dismiss': False,
                'repair': {
                    'id': '22222222-2222-4222-8222-222222222222',
                    'pk': '22222222-2222-4222-8222-222222222222',
                    'maintenance_key': '33333333-3333-4333-8333-333333333333',
                    'plan_name': 'Plano E2E',
                    'button_name': 'Bomba E2E',
                    'piece': 'Sello mecánico',
                    'defect': 'Fuga leve',
                    'assigner_name': 'Admin',
                    'assignee_name': 'Prueba Chrome',
                    'status': 'open',
                    'attempt': 0,
                    'assigned_by_me': False,
                    'can_review_me': False,
                    'evidence': [],
                    'active_parts': [],
                },
            }],
            'reviews': [{
                'pk': 91,
                'button_name': 'Bomba E2E',
                'title': 'Revisión filtro',
                'description': 'Adjunto evidencia.',
                'submitted_by': 'Operario',
                'performed_on': '2026-12-18',
                'drive_images': ['1'],
                'active_parts': [],
            }],
            'events': [],
        }
        tiny_png = base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
        )

        fail_inbox = {'active': True}

        def fake_cloud(path, data=None, *, output=None, method=None, timeout=None):
            if path == '/health':
                return {'status': 'ok', 'protocol': 2}
            if path == '/auth/login':
                return {'user': identity, 'access_token': 'e2e-tok', 'offline_until': time.time() + 86400}
            if path == '/auth/logout':
                return {}
            if path == '/projects':
                return {'projects': []}
            if path == '/inbox' or path.startswith('/inbox?'):
                if fail_inbox['active']:
                    raise cloud.CloudError('Sin conexión con la nube.', 503)
                return inbox_payload
            if path.startswith('/inbox/changes'):
                rev = path.split('revision=')[-1] if 'revision=' in path else ''
                return {'changed': rev != inbox_payload['revision']}
            if path.startswith('/spare-parts'):
                return {'parts': []}
            if path.startswith('/directory'):
                return {'users': []}
            if path.startswith('/inbox/repairs/submit/') or path.startswith('/inbox/repairs/confirm/'):
                return {'committed': True}
            if path.startswith('/maintenance/'):
                return {'ok': True}
            if path.endswith('/image/1') or 'image' in path:
                if output is not None:
                    Path(output).write_bytes(tiny_png)
                    return None
                return {'content': base64.b64encode(tiny_png).decode()}
            return {}

        nonce = secrets.token_urlsafe(16)
        static_root = ROOT / 'android/app/src/main/assets'
        web_root = ROOT / 'web'

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def respond(self, status, body, headers=None):
                self.send_response(status)
                for key, value in (headers or {}).items():
                    if key.lower() not in ('content-length', 'set-cookie', 'connection'):
                        self.send_header(key, str(value))
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = urlsplit(self.path).path
                if path.startswith(('/static/', '/native/')):
                    target = (static_root / path.lstrip('/')) if path.startswith('/static/') else (web_root / path.lstrip('/'))
                    if '..' in path or not target.is_file():
                        self.respond(404, b'Not found')
                        return
                    media = 'application/javascript' if target.suffix in ('.js', '.mjs') else (mimetypes.guess_type(str(target))[0] or 'application/octet-stream')
                    self.respond(200, target.read_bytes(), {'Content-Type': media})
                    return
                if path == '/notificaciones/mantenciones/91/imagen/1/':
                    self.respond(200, tiny_png, {'Content-Type': 'image/png'})
                    return
                result = json.loads(engine.resource('https://appassets.androidplatform.net' + self.path))
                data = Path(result['file']).read_bytes() if 'file' in result else result.get('text', '').encode()
                if 'text/html' in result['headers'].get('Content-Type', ''):
                    shim = (
                        '<script>const pf=window.fetch.bind(window);'
                        'window.PlanosNative={postMessage(m){pf("/__native__",{method:"POST",'
                        'headers:{"Content-Type":"application/json","X-Preview-Session":'
                        + json.dumps(nonce)
                        + '},body:m}).then(r=>r.text()).then(data=>this.onmessage({data}));}};</script>'
                    )
                    data = data.replace(b'<script src="/native/transport.js">', shim.encode() + b'<script src="/native/transport.js">')
                self.respond(result['status'], data, result['headers'])

            def do_POST(self):
                if self.path != '/__native__' or self.headers.get('X-Preview-Session') != nonce:
                    self.respond(403, b'Forbidden')
                    return
                length = int(self.headers.get('Content-Length', '0'))
                data = json.loads(self.rfile.read(length))
                result = {'id': data['id']}
                try:
                    if data['type'] == 'request':
                        request = data['request']
                        u = urlsplit(request['url'])
                        request['url'] = 'https://appassets.androidplatform.net' + u.path + ('?' + u.query if u.query else '')
                        result['result'] = json.loads(engine.dispatch(json.dumps(request)))
                    elif data['type'] == 'upload':
                        result['result'] = engine.upload_chunk(data['file'], data['data'], data.get('last', False), data.get('expectedUser', ''))
                    elif data['type'] == 'sync':
                        result['result'] = {'retry': False, 'message': 'ok'}
                    elif data['type'] == 'app-version':
                        result['result'] = {'version': '0.2.21'}
                    elif data['type'] == 'check-update':
                        result['result'] = {'version': '0.2.21', 'currentVersion': '0.2.21', 'available': False}
                    elif data['type'] == 'notifications':
                        result['result'] = {'active': True, 'blocked': False}
                    else:
                        result['error'] = 'unsupported'
                except Exception as exc:
                    result['error'] = str(exc)
                self.respond(200, json.dumps(result).encode(), {'Content-Type': 'application/json'})

        pdf_buf = io.BytesIO()
        pw = PdfWriter()
        pw.add_blank_page(width=500, height=700)
        pw.write(pdf_buf)
        pdf_path = Path(directory) / 'e2e.pdf'
        pdf_path.write_bytes(pdf_buf.getvalue())

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        base_url = f'http://127.0.0.1:{server.server_address[1]}'
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch('android_runtime.cloud.request', side_effect=fake_cloud), \
                    patch('android_runtime.publication.synchronize', return_value={'retry': False, 'syncing': False, 'count': 0}):
                with sync_playwright() as p:
                    try:
                        browser = p.chromium.launch(headless=True)
                    except Exception:
                        browser = p.chromium.launch(channel='chrome', headless=True)
                    context = browser.new_context(viewport={'width': 1280, 'height': 840})
                    page = context.new_page()
                    errors = []
                    page.on('pageerror', lambda e: errors.append(str(e)))
                    page.goto(base_url, wait_until='domcontentloaded', timeout=30000)
                    page.wait_for_function('window.projectWorkspace && window.relPWA && !document.getElementById("appScreen")?.hidden', timeout=15000)

                    if not page.evaluate('Boolean(appState.user)'):
                        page.locator('#usernameInput').fill('12345678-5')
                        page.locator('#passwordInput').fill('pass')
                        page.wait_for_function('!document.getElementById("btnLogin")?.disabled', timeout=10000)
                        page.locator('#btnLogin').click()
                    page.wait_for_function('Boolean(appState.user)', timeout=15000)

                    # Check native modal has NO Sincronizar pendientes / borradores
                    page.locator('#userMenuBtn').click()
                    page.locator('#nativeDeviceMenu button').click()
                    page.wait_for_function('document.querySelector("dialog.pwa-panel")?.open === true', timeout=5000)
                    assert page.locator('#nativeSync').count() == 0
                    assert page.locator('#nativeProjects').count() == 0
                    assert 'Sincronizar pendientes' not in page.locator('dialog.pwa-panel').text_content()
                    page.locator('dialog.pwa-panel .pwa-close').click()

                    # Open #inboxPanel while cloud is unreachable -> verify error + Retry recover cleanly!
                    page.locator('a[data-open-inbox]').click()
                    page.wait_for_function('document.getElementById("inboxPanel")?.open === true', timeout=8000)
                    page.wait_for_function('document.querySelector("#inboxPanel [data-inbox-retry]")?.hidden === false', timeout=8000)
                    assert 'Cargando notificaciones' not in (page.locator('#inboxPanel [data-inbox-body]').text_content() or '')
                    fail_inbox['active'] = False
                    page.locator('#inboxPanel [data-inbox-retry]').click()
                    page.wait_for_selector('#inboxPanel [data-evidence-preview]', timeout=10000)
                    page.locator('#inboxPanel [data-evidence-preview]').first.click()
                    page.wait_for_function('document.querySelector("#inboxPanel dialog.evidence-lightbox")?.open === true', timeout=5000)
                    page.locator('#inboxPanel dialog.evidence-lightbox [data-evidence-close]').first.click()
                    page.wait_for_function('document.querySelector("#inboxPanel dialog.evidence-lightbox")?.open === false', timeout=5000)
                    assert page.evaluate('document.getElementById("inboxPanel").open === true')
                    # Submit repair modal WITHOUT attaching any image -> must close modal, zero 5 MB error
                    page.locator('#inboxPanel button[data-open-dialog="report-42"]').click()
                    page.wait_for_function('document.getElementById("report-42")?.open === true', timeout=5000)
                    page.locator('#report-42 input[name="title"]').fill('Sello cambiado')
                    page.locator('#report-42 textarea[name="description"]').fill('Sin imagen adjunta')
                    page.locator('#report-42 button[type="submit"]').click()
                    page.wait_for_function('!document.getElementById("report-42") || document.getElementById("report-42").open === false', timeout=8000)
                    assert '5 MB' not in (page.locator('#inboxPanel').text_content() or '')
                    page.locator('#inboxPanel [data-inbox-back]').click()
                    page.wait_for_function('document.getElementById("inboxPanel")?.open === false', timeout=5000)

                    # Verify offline new PDF import shows required cloud error (no offline draft editor)
                    page.locator('#btnGoToPdfSection').click()
                    page.evaluate('Object.defineProperty(navigator, "onLine", { configurable: true, get: () => false })')
                    page.locator('#pdfFileInput').set_input_files(str(pdf_path))
                    page.wait_for_function('Boolean(document.getElementById("pdfError")?.textContent)', timeout=10000)
                    assert 'Sin conexión con la nube' in page.locator('#pdfError').text_content()
                    page.evaluate('Object.defineProperty(navigator, "onLine", { configurable: true, get: () => true })')

                    # Import PDF online -> simulate conflict row -> banner displays & Actualizar desde la nube clears it
                    page.locator('#pdfFileInput').set_input_files(str(pdf_path))
                    page.wait_for_function("projectWorkspace.active?.kind === 'pdf' && !projectWorkspace.active.isBusy()", timeout=20000)
                    assert page.evaluate('projectWorkspace.active.plan.auto_save === true') is True
                    active_plan_info = page.evaluate('({ key: projectWorkspace.active.plan.cloud_key, id: projectWorkspace.active.plan.id })')
                    import concurrent.futures
                    from django.db import connections as _conns

                    def _db_call(fn):
                        def _run():
                            try:
                                return fn()
                            finally:
                                _conns.close_all()
                        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                            return pool.submit(_run).result()

                    conflict_op_pk = _db_call(lambda: PendingOperation.objects.create(
                        entity=active_plan_info['key'], kind='project', state='conflict',
                        error='El proyecto cambió en la nube. Se conserva tu copia local para revisar los cambios.',
                        payload={'plan_id': active_plan_info['id'], 'saved_id': 1, 'name': 'e2e.pdf', 'kind': 'pdf'},
                    ).pk)
                    assert page.evaluate('() => window.projectWorkspace.checkPlanConflicts()') is True
                    page.wait_for_function('document.getElementById("planConflictBanner")?.hidden === false', timeout=5000)
                    page.locator('#planConflictBanner [data-conflict-refresh]').click()
                    page.wait_for_function('document.getElementById("planConflictBanner")?.hidden === true', timeout=8000)
                    assert not _db_call(lambda: PendingOperation.objects.filter(pk=conflict_op_pk).exists())
                    native_after = page.evaluate("async () => await (await fetch('/api/native/state/')).json()")
                    assert not any(r['entity'] == active_plan_info['key'] for r in native_after['rows']), native_after
                    # Also verify non-blocking logout with a queued op succeeds immediately (not 409)
                    _db_call(lambda: PendingOperation.objects.create(
                        entity=active_plan_info['key'], kind='project', state='pending',
                        payload={'plan_id': active_plan_info['id'], 'saved_id': 1, 'name': 'e2e.pdf', 'kind': 'pdf'},
                    ))
                    assert page.evaluate("async () => (await (await fetch('/api/native/state/')).json()).count") >= 1
                    assert page.evaluate('''async () => {
                        const r = await fetch('/api/auth/logout/', { method: 'POST', headers: { 'X-CSRFToken': csrfToken() } });
                        return r.status;
                    }''') == 200

                    assert not errors, f'Browser errors: {errors}'
                    browser.close()
        finally:
            server.shutdown()
            server.server_close()
            from django.db import connections
            connections.close_all()
    print('[OK] mandatory_autosave_parity_smoke Chrome E2E checks passed')


if __name__ == '__main__':
    run_runtime_checks()
    run_frontend_vm_checks()
    run_browser_e2e_checks()
    print('ALL MANDATORY AUTOSAVE PARITY CHECKS PASSED')
