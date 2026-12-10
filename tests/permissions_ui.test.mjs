import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';

const WORKFLOW_PATH = path.resolve('android/app/src/main/assets/static/mobileApp/project-workflow.js');
const SOURCE = fs.readFileSync(WORKFLOW_PATH, 'utf8');

function extractPermissionsModule() {
  const start = SOURCE.indexOf('const permissionDialog = document.createElement');
  const end = SOURCE.indexOf('const uploadStages = {');
  assert.ok(start > 0 && end > start, 'Could not locate permission dialog block in project-workflow.js');
  return SOURCE.slice(start, end);
}

class FakeOption {
  constructor(text, value = '') {
    this.textContent = String(text);
    this.value = String(value);
    this.disabled = false;
  }
}

class FakeElement {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.listeners = new Map();
    this.dataset = {};
    this.attributes = {};
    this._hidden = false;
    this._disabled = false;
    this._value = '';
    this.className = '';
    this.textContent = '';
    this.type = '';
    this.open = false;
    this.innerHTMLValue = '';
  }

  set hidden(val) {
    this._hidden = Boolean(val);
  }
  get hidden() {
    return this._hidden;
  }
  set disabled(val) {
    this._disabled = Boolean(val);
  }
  get disabled() {
    return this._disabled;
  }
  set value(val) {
    this._value = String(val);
  }
  get value() {
    return this._value;
  }
  setAttribute(name, value) {
    this.attributes[name] = String(value);
  }
  append(...nodes) {
    for (const node of nodes) {
      if (node instanceof FakeOption && this.tagName === 'SELECT') {
        this.children.push(node);
        if (this.children.length === 1 && !this._value) this._value = node.value;
      } else {
        this.children.push(node);
      }
    }
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.append(...nodes);
  }
  addEventListener(type, fn) {
    const list = this.listeners.get(type) || [];
    list.push(fn);
    this.listeners.set(type, list);
  }
  dispatchEvent(type) {
    for (const fn of this.listeners.get(type) || []) fn({ target: this });
  }
  showModal() {
    this.open = true;
  }
  close() {
    this.open = false;
  }
  click() {
    if (this.onclick) this.onclick();
  }
  set innerHTML(html) {
    this.innerHTMLValue = String(html);
    if (html.includes('plan-permission-users')) {
      this._users = new FakeElement('div');
      this._users.className = 'plan-permission-users';
      this._status = new FakeElement('p');
      this._status.className = 'plan-permission-status';
      this._close = new FakeElement('button');
      this._save = new FakeElement('button');
      this.children = [this._users, this._status, this._close, this._save];
    }
  }
  get innerHTML() {
    return this.innerHTMLValue;
  }
  querySelector(selector) {
    const queue = [...this.children];
    while (queue.length) {
      const node = queue.shift();
      if (!(node instanceof FakeElement)) continue;
      if (selector === '.plan-permission-users' && node.className.includes('plan-permission-users')) return node;
      if (selector === '.plan-permission-status' && node.className.includes('plan-permission-status')) return node;
      if (selector === '[data-permission-close]' && node === this._close) return node;
      if (selector === '[data-permission-save]' && node === this._save) return node;
      if (selector === '[data-permission-user-select]' && node.dataset.permissionUserSelect) return node;
      if (selector === '[data-permission-controls]' && node.dataset.permissionControls) return node;
      if (selector === '[data-permission-level-select]' && node.dataset.permissionLevelSelect) return node;
      if (selector === '[data-permission-sector-select]' && node.dataset.permissionSectorSelect) return node;
      if (selector === '[data-permission-summary]' && node.dataset.permissionSummary) return node;
      queue.push(...node.children);
    }
    return null;
  }
}

function createPermissionDialogHarness({ responseData }) {
  const posted = [];
  const statuses = [];
  const fakeDoc = {
    body: new FakeElement('body'),
    createElement: (tag) => new FakeElement(tag),
  };
  const snippet = extractPermissionsModule();
  const sandbox = {
    document: fakeDoc,
    Option: FakeOption,
    Number,
    String,
    Array,
    Map,
    Set,
    active: { kind: 'pdf', plan: { permissions_url: '/permissions', sectors: responseData.sectors } },
    rights: () => ({ can_manage_plan_permissions: true }),
    isBusy: () => false,
    appState: { user: { id: 1 } },
    request: async () => responseData,
    post: async (url, payload) => { posted.push({ url, payload }); },
    status: (msg) => { statuses.push(msg); },
  };
  vm.runInNewContext(`${snippet}; this.__api = { permissionDialog, managePermissions, permissionUserLabel };`, sandbox);
  return { ...sandbox.__api, posted, statuses };
}

test('permissions UI never appends account.username or exposes Supabase IDs', () => {
  const block = extractPermissionsModule();
  assert.equal(block.includes('account.username'), false);
  const { permissionUserLabel } = createPermissionDialogHarness({
    responseData: { sectors: [], users: [] },
  });
  assert.equal(permissionUserLabel({ name: 'Ana Operadora', username: 'company_member_uuid-123' }), 'Ana Operadora');
  assert.equal(permissionUserLabel({ name: 'company_member_uuid-123', rut: '11111111-1' }), '11111111-1');
  assert.equal(permissionUserLabel({ name: 'company_member_uuid-123' }), 'Usuario');
  assert.equal(permissionUserLabel({ name: 'company_owner' }), 'Usuario');
});

test('permissions UI flows from user dropdown -> permission dropdown -> sector dropdown and submits cleanly', async () => {
  const responseData = {
    supports_sectors: true,
    permission_scope: 'full',
    allowed_levels: ['add', 'sector', 'full'],
    sectors: [
      { id: 'sec-1', name: 'Caldera', page: 1 },
      { id: 'sec-2', name: 'Bomba', page: 2 },
    ],
    users: [
      { id: 10, name: 'Ana Operadora', can_edit: false, level: '', sector_id: '' },
      { id: 11, name: 'Pedro Técnico', can_edit: true, level: 'add', sector_id: '' },
    ],
  };
  const { permissionDialog, managePermissions, posted, statuses } = createPermissionDialogHarness({ responseData });
  await managePermissions();

  const userSelect = permissionDialog.querySelector('[data-permission-user-select]');
  const controls = permissionDialog.querySelector('[data-permission-controls]');
  const levelSelect = permissionDialog.querySelector('[data-permission-level-select]');
  const sectorSelect = permissionDialog.querySelector('[data-permission-sector-select]');
  const summary = permissionDialog.querySelector('[data-permission-summary]');
  const saveBtn = permissionDialog.querySelector('[data-permission-save]');

  assert.equal(userSelect.children.map(o => o.textContent).join('|'), 'Selecciona un usuario…|Ana Operadora|Pedro Técnico');
  assert.equal(controls.hidden, true, 'Permission controls must remain hidden until a user is selected');

  // Selecting a user reveals permission dropdown.
  userSelect.value = '10';
  userSelect.dispatchEvent('change');
  assert.equal(controls.hidden, false);
  assert.equal(levelSelect.children.map(o => o.value).join(','), ',add,sector,full');
  assert.equal(sectorSelect.disabled, true);

  // Choosing "sector" reveals sector dropdown and selects first sector.
  levelSelect.value = 'sector';
  levelSelect.dispatchEvent('change');
  assert.equal(sectorSelect.disabled, false);
  sectorSelect.value = 'sec-2';
  sectorSelect.dispatchEvent('change');
  assert.equal(summary.children.length, 3); // heading + 2 items (10 and 11)

  saveBtn.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(posted.length, 1);
  assert.deepEqual(structuredClone(posted[0].payload), {
    grants: [
      { user_id: 11, level: 'add' },
      { user_id: 10, level: 'sector', sector_id: 'sec-2' },
    ],
  });
  assert.deepEqual(structuredClone(statuses), ['Permisos de edición actualizados.']);
});

test('sector_creator scope restricts UI dropdown to Solo en sector and only own sectors', async () => {
  const responseData = {
    supports_sectors: true,
    permission_scope: 'sector_creator',
    allowed_levels: ['sector'],
    sectors: [{ id: 'sec-own', name: 'Mi Sector', page: 1 }],
    users: [{ id: 20, name: 'Rosa Operaria', can_edit: false, level: '', sector_id: '' }],
  };
  const { permissionDialog, managePermissions, posted } = createPermissionDialogHarness({ responseData });
  await managePermissions();

  const userSelect = permissionDialog.querySelector('[data-permission-user-select]');
  const levelSelect = permissionDialog.querySelector('[data-permission-level-select]');
  const sectorSelect = permissionDialog.querySelector('[data-permission-sector-select]');
  const saveBtn = permissionDialog.querySelector('[data-permission-save]');

  userSelect.value = '20';
  userSelect.dispatchEvent('change');
  assert.deepEqual(levelSelect.children.map(o => o.value), ['', 'sector']);
  levelSelect.value = 'sector';
  levelSelect.dispatchEvent('change');
  assert.deepEqual(sectorSelect.children.map(o => o.value), ['sec-own']);

  saveBtn.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(structuredClone(posted[0].payload), {
    grants: [{ user_id: 20, level: 'sector', sector_id: 'sec-own' }],
  });
});
