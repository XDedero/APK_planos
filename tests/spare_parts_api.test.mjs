import test from 'node:test';
import assert from 'node:assert/strict';
import {webcrypto} from 'node:crypto';
import {createSpareParts} from '../supabase-api/functions/mobile-api/spare_parts.mjs';
import {createInbox} from '../supabase-api/functions/mobile-api/inbox.mjs';
import {createRepairs} from '../supabase-api/functions/mobile-api/repairs.mjs';

globalThis.crypto ??= webcrypto;

class PublicError extends Error {
  constructor(message, status = 400) {
    super(message);
    this.status = status;
  }
}

const COMPANY = '5ce63a52-107b-44b6-a986-925d9e02ad24';
const CAT_MOTORS = '11111111-1111-4111-8111-111111111111';
const CAT_VALVES = '22222222-2222-4222-8222-222222222222';
const MAINT_KEY = '33333333-3333-4333-8333-333333333333';
const REPAIR_ID = '44444444-4444-4444-8444-444444444444';
const OP_MAINT_1 = '55555555-5555-4555-8555-555555555555';
const OP_MAINT_2 = '66666666-6666-4666-8666-666666666666';
const OP_REPAIR_1 = '77777777-7777-4777-8777-777777777777';

const ownerUser = {
  company_id: COMPANY, principal_id: 'owner:1', username: 'company_owner',
  first_name: 'Owner', last_name: 'Uno', role: 'administrator', primary_administrator: true,
};
const adminTwo = {
  company_id: COMPANY, principal_id: 'member:2', username: 'company_member_2',
  first_name: 'Admin', last_name: 'Dos', role: 'administrator', primary_administrator: false,
};
const adminThree = {
  company_id: COMPANY, principal_id: 'member:3', username: 'company_member_3',
  first_name: 'Admin', last_name: 'Tres', role: 'administrator', primary_administrator: false,
};
const workerUser = {
  company_id: COMPANY, principal_id: 'member:4', username: 'company_member_4',
  first_name: 'Trabajador', last_name: 'Cuatro', role: 'worker', primary_administrator: false,
};

function createSpareHarness() {
  const state = {
    users: [
      {id: 1, username: 'company_owner', first_name: 'Owner', last_name: 'Uno', is_active: true, role: 'administrator', primary: true, primary_administrator: true},
      {id: 2, username: 'company_member_2', first_name: 'Admin', last_name: 'Dos', is_active: true, role: 'administrator', primary: false, primary_administrator: false},
      {id: 3, username: 'company_member_3', first_name: 'Admin', last_name: 'Tres', is_active: true, role: 'administrator', primary: false, primary_administrator: false},
      {id: 4, username: 'company_member_4', first_name: 'Trabajador', last_name: 'Cuatro', is_active: true, role: 'worker', primary: false, primary_administrator: false},
    ],
    categories: [
      {id: CAT_MOTORS, name: 'Motores'},
      {id: CAT_VALVES, name: 'Válvulas'},
    ],
    spareParts: [],
    movements: [],
    partUsages: [],
    pdfplans: [
      {id: 10, cloud_key: 'plan-1', name: 'Planta Central', imported_by_id: 1, owner_username: 'company_owner', draft_of_id: null},
    ],
    pdfmarkers: [
      {
        id: 20, plan_id: 10, page: 1, x: 0.5, y: 0.5, label: 'Bomba Principal', sheet_name: 'Bomba Principal',
        category_id: CAT_MOTORS, button_creator: 'company_member_4',
        last_maintenance: '2026-09-01', next_maintenance: '2026-12-01',
        maintenance_key: MAINT_KEY, maintenance_unit: 'months', maintenance_interval: 3,
        maintenance_responsibles: ['company_member_4'],
        maintenance_supervisors: ['company_member_2', 'company_member_3'],
        maintenance_defects: [],
      },
    ],
    submissions: [],
    reportRequests: new Map(),
    operations: new Map(),
    repairs: [],
    evidences: [],
    notifications: [],
    latest: new Map(),
    inboxStates: new Map(),
    nextId: 100,
  };

  const catName = id => state.categories.find(c => c.id === id)?.name || '';
  const filterParts = (s, args) => {
    let list = [...state.spareParts];
    if (s.includes('ORDER BY s.id FOR UPDATE OF s')) {
      return list.filter(p => args[0].includes(p.id)).sort((a, b) => a.id - b.id).map(p => ({...p, category_name: catName(p.category_id)}));
    }
    if (s.includes('WHERE s.id = ANY($1::bigint[])')) {
      return list.filter(p => args[0].includes(p.id)).map(p => ({...p, category_name: catName(p.category_id)}));
    }
    if (s.includes('WHERE s.id=$1')) {
      return list.filter(p => p.id === args[0]).map(p => ({...p, category_name: catName(p.category_id)}));
    }
    let idx = 0;
    if (s.includes('s.name ILIKE')) {
      const term = String(args[idx++]).replaceAll('%', '').toLowerCase();
      list = list.filter(p =>
        p.name.toLowerCase().includes(term)
        || p.code.toLowerCase().includes(term)
        || p.description.toLowerCase().includes(term)
        || catName(p.category_id).toLowerCase().includes(term)
      );
    }
    if (s.includes('s.is_mandatory = true')) list = list.filter(p => p.is_mandatory);
    if (s.includes('s.is_mandatory = false')) list = list.filter(p => !p.is_mandatory);
    if (s.includes('s.category_id IS NULL')) list = list.filter(p => !p.category_id);
    if (s.includes('WHERE') && s.includes('s.category_id = $')) {
      const cid = args[idx++];
      list = list.filter(p => p.category_id === cid);
    }
    if (s.includes('WHERE false')) list = [];
    if (s.includes('s.stock IS NOT NULL AND s.min_stock IS NOT NULL')) {
      list = list.filter(p => p.stock !== null && p.min_stock !== null && p.stock <= p.min_stock);
    }
    if (s.includes('s.stock = 0')) list = list.filter(p => p.stock === 0);
    const preferred = s.includes('CASE WHEN s.category_id =') ? args[idx++] : '';
    list.sort((a, b) => {
      if (preferred) {
        const ra = a.category_id === preferred ? 0 : 1;
        const rb = b.category_id === preferred ? 0 : 1;
        if (ra !== rb) return ra - rb;
      }
      return a.name_key.localeCompare(b.name_key) || (a.id - b.id);
    });
    return list.map(p => ({...p, category_name: catName(p.category_id)}));
  };

  const q = async (sql, args = []) => {
    const s = sql.replace(/\s+/g, ' ').trim();
    if (s.includes('information_schema.tables')) return [{ok: 1}];
    if (s.includes('information_schema.columns')) return [{column_name: 'used_parts'}];
    if (s.startsWith('SELECT to_char(') && s.includes('AS today')) return [{today: '2026-12-07'}];
    if (s.startsWith('SELECT to_char(') && s.includes('AS revision')) {
      return [{day: '2026-12-07', revision: state.inboxStates.get(String(args[0])) || ''}];
    }
    if (s.includes('FROM "tenant_') && s.includes('mobileApp_buttoncategory"') && !s.includes('mobileApp_sparepart"') && !s.includes('mobileApp_pdfmarker"')) {
      if (s.includes('WHERE id=$1::uuid')) {
        return state.categories.filter(c => c.id === args[0]);
      }
      return state.categories;
    }
    if (s.includes('FROM "tenant_') && s.includes('auth_user" u LEFT JOIN')) {
      if (s.includes("='administrator'")) return state.users.filter(u => u.is_active && u.role === 'administrator');
      return state.users.filter(u => u.is_active);
    }
    if (s.includes('mobileApp_planrole"')) return [];
    if (s.includes('mobileApp_sparepart"')) {
      if (s.startsWith('SELECT count(*)')) {
        return [{
          total: state.spareParts.length,
          mandatory: state.spareParts.filter(p => p.is_mandatory).length,
          low_stock: state.spareParts.filter(p => p.stock !== null && p.min_stock !== null && p.stock <= p.min_stock).length,
        }];
      }
      if (s.startsWith('DELETE FROM')) {
        const partId = args[0];
        const hasChild = state.movements.some(m => m.spare_part_id === partId)
          || state.partUsages.some(u => u.spare_part_id === partId)
          || state.notifications.some(n => n.spare_part_id === partId);
        if (hasChild) {
          const err = new Error('update or delete on table "mobileApp_sparepart" violates foreign key constraint');
          err.code = '23503';
          throw err;
        }
        const before = state.spareParts.length;
        state.spareParts = state.spareParts.filter(p => p.id !== partId);
        return state.spareParts.length < before ? [{id: partId}] : [];
      }
      if (s.startsWith('INSERT INTO')) {
        if (state.spareParts.some(p => p.name_key === args[1])) {
          const err = new Error('duplicate');
          err.code = '23505';
          throw err;
        }
        const row = {
          id: ++state.nextId, name: args[0], name_key: args[1], code: args[2], description: args[3],
          is_mandatory: args[4], stock: args[5], min_stock: args[6], alert_enabled: args[7],
          low_stock_alert_active: false, category_id: args[8], created_by_id: args[9], updated_by_id: args[9],
        };
        state.spareParts.push(row);
        return [{...row}];
      }
      if (s.startsWith('UPDATE') && s.includes('SET low_stock_alert_active=')) {
        const p = state.spareParts.find(row => row.id === args[0]);
        if (p) p.low_stock_alert_active = s.includes('low_stock_alert_active=true');
        return [];
      }
      if (s.startsWith('UPDATE') && s.includes('SET stock=$2')) {
        const p = state.spareParts.find(row => row.id === args[0]);
        if (p) p.stock = args[1];
        return [];
      }
      if (s.startsWith('UPDATE') && s.includes('SET name=$2')) {
        const p = state.spareParts.find(row => row.id === args[0]);
        if (state.spareParts.some(other => other.id !== args[0] && other.name_key === args[2])) {
          const err = new Error('duplicate');
          err.code = '23505';
          throw err;
        }
        Object.assign(p, {
          name: args[1], name_key: args[2], code: args[3], description: args[4], is_mandatory: args[5],
          stock: args[6], min_stock: args[7], alert_enabled: args[8], category_id: args[9], updated_by_id: args[10],
        });
        return [{...p}];
      }
      return filterParts(s, args);
    }
    if (s.includes('mobileApp_sparepartmovement"')) {
      if (s.startsWith('DELETE FROM') && s.includes('WHERE spare_part_id=$1')) {
        state.movements = state.movements.filter(m => m.spare_part_id !== args[0]);
        return [];
      }
      if (s.startsWith('INSERT INTO')) {
        state.movements.push({
          id: ++state.nextId, spare_part_id: args[0], movement_type: args[1],
          delta: args[2], stock_after: args[3], note: args[4], actor_id: args[5], created_at: '2026-12-07T12:00:00Z',
        });
        return [];
      }
      return state.movements
        .filter(m => m.spare_part_id === args[0])
        .slice()
        .sort((a, b) => b.id - a.id)
        .map(m => {
          const u = state.users.find(row => row.id === m.actor_id);
          return {...m, username: u?.username || '', first_name: u?.first_name || '', last_name: u?.last_name || ''};
        });
    }
    if (s.includes('mobileApp_maintenancepartusage"')) {
      if (s.startsWith('UPDATE') && s.includes('SET spare_part_id=NULL')) {
        for (const u of state.partUsages) {
          if (u.spare_part_id === args[0]) u.spare_part_id = null;
        }
        return [];
      }
      if (s.startsWith('UPDATE') && s.includes('SET submission_id=NULL')) {
        for (const u of state.partUsages) {
          if (u.submission_id === args[0]) u.submission_id = null;
        }
        return [];
      }
      if (s.startsWith('INSERT INTO')) {
        state.partUsages.push({
          id: ++state.nextId, submission_id: args[0], repair_id: args[1], maintenance_key: args[2],
          spare_part_id: args[3], part_name: args[4], part_code: args[5], category_name: args[6],
          is_mandatory: args[7], quantity: args[8], stock_deducted: args[9], status: 'reserved', created_by_id: args[10],
        });
        return [];
      }
      if (s.startsWith('UPDATE') && s.includes("SET status='applied'")) {
        const updated = [];
        for (const u of state.partUsages) {
          const match = s.includes('submission_id=$1') ? u.submission_id === args[0] : u.repair_id === args[0];
          if (match && u.status === 'reserved') {
            u.status = 'applied';
            updated.push({...u});
          }
        }
        return updated;
      }
      if (s.startsWith('UPDATE') && s.includes("SET status='restored'")) {
        for (const u of state.partUsages) {
          if (args[0].includes(u.id)) u.status = 'restored';
        }
        return [];
      }
      if (s.includes("status='applied'") && s.includes('ANY($1::uuid[])')) {
        return state.partUsages.filter(u => args[0].includes(u.repair_id) && u.status === 'applied');
      }
      if (s.includes("status='applied'")) {
        return state.partUsages.filter(u => u.repair_id === args[0] && u.status === 'applied');
      }
      if (s.includes("status='reserved'") && s.includes('ANY($1::bigint[])')) {
        return state.partUsages.filter(u => args[0].includes(u.submission_id) && u.status === 'reserved');
      }
      if (s.includes("status='reserved'") && s.includes('ANY($1::uuid[])')) {
        return state.partUsages.filter(u => args[0].includes(u.repair_id) && u.status === 'reserved');
      }
      if (s.includes("status='reserved'")) {
        const matchFn = s.includes('submission_id=$1') ? (u => u.submission_id === args[0]) : (u => u.repair_id === args[0]);
        return state.partUsages.filter(u => matchFn(u) && u.status === 'reserved');
      }
      return [];
    }
    if (s.includes('mobileApp_pdfmarker') && s.includes('mobileApp_pdfplan')) {
      if (s.includes('b.next_maintenance <=')) {
        return state.pdfmarkers
          .filter(m => m.next_maintenance <= '2026-12-09' && (m.maintenance_responsibles || []).includes(args[0]))
          .map(m => ({
            maintenance_key: m.maintenance_key, button_name: m.label, plan_name: 'Planta Central',
            last_maintenance: m.last_maintenance, due_date: m.next_maintenance, day: '2026-12-07',
            overdue: m.next_maintenance < '2026-12-07', category_name: catName(m.category_id),
          }));
      }
      if (s.includes('b.maintenance_key=$1::uuid')) {
        const m = state.pdfmarkers.find(row => row.maintenance_key === args[0]);
        if (!m) return [];
        const p = state.pdfplans.find(row => row.id === m.plan_id);
        return [{
          ...m, last_day: m.last_maintenance, due_day: m.next_maintenance,
          plan_name: p.name, imported_by_id: p.imported_by_id, owner_username: p.owner_username,
          plan_pk: p.id, category_name: catName(m.category_id), kind: 'pdf', marker: 'pdfmarker',
        }];
      }
    }
    if (s.startsWith('UPDATE') && s.includes('mobileApp_pdfmarker"') && s.includes('SET last_maintenance=$2')) {
      const m = state.pdfmarkers.find(row => row.id === args[0]);
      if (m) {
        m.last_maintenance = args[1];
        m.next_maintenance = args[2];
      }
      return [];
    }
    if (s.includes('mobileApp_maintenanceinboxstate"')) {
      if (s.startsWith('INSERT INTO')) {
        state.inboxStates.set(String(args[0]), args[1]);
        return [];
      }
    }
    if (s.includes('app_mobile.report_requests')) {
      if (s.startsWith('SELECT *')) {
        const r = state.reportRequests.get(args[0]);
        return r ? [r] : [];
      }
      if (s.startsWith('INSERT INTO')) {
        state.reportRequests.set(args[0], {operation_id: args[0], report_id: args[3], expected_photos: args[4], confirmed: false});
        return [];
      }
      if (s.startsWith('UPDATE')) {
        const r = state.reportRequests.get(args[0]);
        if (r) r.confirmed = true;
        return [];
      }
      if (s.startsWith('DELETE FROM')) {
        for (const [k, v] of state.reportRequests.entries()) {
          if (v.report_id === args[1]) state.reportRequests.delete(k);
        }
        return [];
      }
    }
    if (s.includes('app_mobile.operations')) {
      if (s.startsWith('SELECT *')) {
        const op = state.operations.get(args[0]);
        return op ? [op] : [];
      }
      if (s.startsWith("UPDATE app_mobile.operations SET state='conflict'")) {
        const kind = s.includes("'maintenance_report'") ? 'maintenance_report' : 'repair_report';
        for (const op of state.operations.values()) {
          if (op.entity === args[1] && op.kind === kind && ['reserved', 'uploaded'].includes(op.state) && op.principal_id === args[2]) {
            op.state = 'conflict';
          }
        }
        return [];
      }
      if (s.startsWith('INSERT INTO')) {
        const kind = s.includes("'maintenance_report'") ? 'maintenance_report' : 'repair_report';
        for (const existing of state.operations.values()) {
          if (existing.entity === args[3] && ['reserved', 'uploaded'].includes(existing.state)) {
            const err = new Error('duplicate live operation');
            err.code = '23505';
            throw err;
          }
        }
        state.operations.set(args[0], {
          id: args[0], company_id: args[1], principal_id: args[2], entity: args[3], kind,
          base_revision: args[4], payload: structuredClone(args[5]), state: 'reserved',
        });
        return [];
      }
      if (s.startsWith("UPDATE app_mobile.operations SET state='committed'")) {
        const op = state.operations.get(args[0]);
        if (op) op.state = 'committed';
        return [];
      }
    }
    if (s.includes('mobileApp_maintenancesubmission"')) {
      if (s.startsWith('INSERT INTO')) {
        const isPendingInsert = s.includes("'pending'");
        if (isPendingInsert) {
          assert.ok(Array.isArray(args[9]), 'drive_images must be passed as a JSON array (via db.json), never double-encoded string');
        }
        const row = {
          id: ++state.nextId, maintenance_key: args[0], submitted_by_id: args[1], status: isPendingInsert ? 'pending' : 'uploading',
          created_at: '2026-12-07T12:00:00Z', last_maintenance: args[2], due_date: args[3],
          plan_name: args[4], button_name: args[5], responsible_name: args[6], title: args[7],
          description: args[8], drive_images: Array.isArray(args[9]) ? args[9] : JSON.parse(args[9]),
        };
        state.submissions.push(row);
        return [{id: row.id}];
      }
      if (s.startsWith('DELETE FROM')) {
        state.submissions = state.submissions.filter(r => !(r.id === args[0] && r.status === 'uploading'));
        return [];
      }
      if (s.startsWith('UPDATE') && s.includes("SET status='pending'")) {
        const sub = state.submissions.find(r => r.id === args[0]);
        if (sub) sub.status = 'pending';
        return [];
      }
      if (s.startsWith('UPDATE') && s.includes("SET status='cleanup'")) {
        const sub = state.submissions.find(r => r.id === args[0]);
        if (sub) sub.status = 'cleanup';
        return [];
      }
      if (s.startsWith('SELECT id FROM') && s.includes("status='uploading'")) {
        if (s.includes('maintenance_key=$1::uuid')) {
          return state.submissions
            .filter(sub => sub.maintenance_key === args[0] && sub.status === 'uploading' && (args.length < 2 || sub.submitted_by_id === args[1] || sub.stale))
            .map(sub => ({id: sub.id}));
        }
        return state.submissions.filter(sub => sub.status === 'uploading' && sub.stale).map(sub => ({id: sub.id}));
      }
      if (s.includes('WHERE maintenance_key=$1::uuid AND status=\'pending\'')) {
        return state.submissions.filter(sub => sub.maintenance_key === args[0] && sub.status === 'pending').map(() => ({ok: 1}));
      }
      if (s.includes("WHERE maintenance_key=$1 AND status='pending'")) {
        return state.submissions.filter(sub => sub.maintenance_key === args[0] && sub.status === 'pending').map(() => ({ok: 1}));
      }
      if (s.includes('WHERE maintenance_key=$1 AND status IN')) {
        return state.submissions.filter(sub => sub.maintenance_key === args[0] && ['uploading', 'pending'].includes(sub.status)).map(() => ({ok: 1}));
      }
      if (s.includes("status='pending'")) {
        return state.submissions
          .filter(sub => sub.id === args[0] && sub.status === 'pending')
          .map(sub => ({...sub, pk: sub.id, last_day: sub.last_maintenance, due_day: sub.due_date, performed: '2026-12-07', photos: Array.isArray(sub.drive_images) ? sub.drive_images.length : 0}));
      }
      if (s.includes("status='uploading'")) {
        return state.submissions
          .filter(sub => sub.id === args[0] && sub.status === 'uploading')
          .map(sub => ({...sub, last_day: sub.last_maintenance, due_day: sub.due_date}));
      }
    }
    if (s.includes('mobileApp_defectrepair"') && !s.includes('mobileApp_maintenancenotification"')) {
      if (s.includes('WHERE id = ANY($1::uuid[])')) {
        return state.repairs.filter(r => args[0].includes(r.id)).map(r => ({...r, pk: r.id}));
      }
      if (s.includes('WHERE id=$1::uuid FOR UPDATE') && !s.includes("status='done'")) {
        return state.repairs.filter(r => r.id === args[0]).map(r => ({...r, performed_day: r.performed_on}));
      }
      if (s.includes('WHERE id=$1::uuid AND assignee_id=$2')) {
        return state.repairs.filter(r => r.id === args[0] && r.assignee_id === args[1]);
      }
      if (s.startsWith('UPDATE') && s.includes('SET title=$2')) {
        const r = state.repairs.find(row => row.id === args[0]);
        Object.assign(r, {
          title: args[1], description: args[2], maintenance_title: args[3], maintenance_description: args[4],
          maintenance_result: args[5], attempt: r.attempt + 1, performed_on: args[6], status: 'review',
        });
        return [];
      }
      if (s.startsWith('UPDATE') && s.includes('SET status=$2')) {
        const r = state.repairs.find(row => row.id === args[0]);
        Object.assign(r, {status: args[1], repair_feedback: args[2], maintenance_feedback: args[3], maintenance_result: args[4]});
        return [];
      }
      if (s.includes("WHERE status='done'")) {
        return state.repairs.filter(r => r.status === 'done').map(r => ({...r, pk: r.id}));
      }
    }
    if (s.includes('mobileApp_repairevidence"')) {
      if (s.includes('WHERE repair_id = ANY($1::uuid[])')) {
        return state.evidences.filter(e => args[0].includes(e.repair_id)).map(e => ({pk: e.id, repair_id: e.repair_id, maintenance: e.maintenance}));
      }
      if (s.includes('JOIN')) {
        const e = state.evidences.find(row => row.id === args[0]);
        const r = e && state.repairs.find(rep => rep.id === e.repair_id && rep.status === 'review');
        return e && r ? [{drive_id: e.drive_id, assignee_id: r.assignee_id, assigned_by_id: r.assigned_by_id, maintenance_key: r.maintenance_key}] : [];
      }
      if (s.startsWith('UPDATE') && s.includes('SET repair_id=NULL')) {
        const matching = state.evidences.filter(e => e.repair_id === args[0]);
        for (const e of matching) e.repair_id = null;
        return matching.map(e => ({id: e.id, drive_id: e.drive_id}));
      }
    }
    if (s.includes('mobileApp_latestmaintenance"') && !s.includes('mobileApp_maintenancenotification"') && !s.includes('mobileApp_pdfmarker"')) {
      if (s.startsWith('INSERT INTO')) {
        state.latest.set(args[0], {
          maintenance_key: args[0], title: args[1], description: args[2], performed_on: args[3], used_parts: args[4] || [],
        });
        return [];
      }
      if (s.includes('l.performed_on=')) {
        const l = state.latest.get(args[0]);
        return l && l.performed_on === '2026-12-07' ? [{ok: 1}] : [];
      }
      return [];
    }
    if (s.includes('mobileApp_maintenancenotification"')) {
      if (s.includes("SELECT 1 FROM") && s.includes("kind='retry'")) {
        return state.notifications.filter(n => n.kind === 'retry' && n.maintenance_key === args[0] && n.recipient_id === args[1] && !n.button_deleted);
      }
      if (s.startsWith('SELECT recipient_id FROM') && s.includes("kind='inspect'")) {
        return state.notifications.filter(n => n.repair_id === args[0] && n.kind === 'inspect').map(n => ({recipient_id: n.recipient_id}));
      }
      if (s.startsWith('SELECT *,last_maintenance')) {
        return state.notifications
          .filter(n => n.id === args[0] && n.recipient_id === args[1] && n.responsible_id === args[1] && !n.button_deleted)
          .map(n => ({...n, last_day: n.last_maintenance, due_day: n.due_date}));
      }
      if (s.startsWith('SELECT n.*, n.id AS pk')) {
        return state.notifications
          .filter(n => n.recipient_id === args[0])
          .map(n => {
            const latest = state.latest.get(n.maintenance_key);
            return {
              ...n, pk: n.id, due_date: n.due_date || null, last_maintenance: n.last_maintenance || null, push_state: 'pending',
              latest_title: latest?.title || null, latest_description: latest?.description || null,
              latest_date: latest?.performed_on || null, latest_used_parts: latest?.used_parts || [],
            };
          });
      }
      if (s.startsWith('UPDATE') && s.includes('SET spare_part_id=NULL')) {
        for (const n of state.notifications) {
          if (n.spare_part_id === args[0]) n.spare_part_id = null;
        }
        return [];
      }
      if (s.startsWith('UPDATE') && s.includes("WHERE kind='alert'")) {
        return [];
      }
      if (s.startsWith('UPDATE') && s.includes("WHERE kind='confirmed'")) {
        return [];
      }
      if (s.startsWith('UPDATE') && s.includes("kind='repair'")) {
        for (const n of state.notifications) {
          if (n.repair_id === args[0] && n.kind === 'repair') {
            n.day = args[1];
            n.message = args[2];
          }
        }
        return [];
      }
      if (s.startsWith('INSERT INTO')) {
        if (s.includes("'low_stock'")) {
          for (const target of args[5]) {
            state.notifications.push({
              id: ++state.nextId, kind: 'low_stock', spare_part_id: args[0], recipient_id: target,
              day: '2026-12-07', plan_name: 'Inventario de repuestos', button_name: args[1],
              category_name: args[2], sender_name: '', message: args[3], title: args[4], description: '', button_deleted: false,
            });
          }
          return [];
        }
        if (s.includes("VALUES ('inspect'")) {
          state.notifications.push({
            id: ++state.nextId, kind: 'inspect', repair_id: args[0], recipient_id: args[1], day: args[2],
            plan_name: args[3], button_name: args[4], message: args[5], description: '', sender_name: '', button_deleted: false,
          });
          return [];
        }
        if (s.includes('ON CONFLICT DO NOTHING RETURNING id')) {
          const exists = state.notifications.some(n => n.kind === args[9] && n.maintenance_key === args[0] && n.recipient_id === args[1]);
          if (exists) return [];
          const row = {
            id: ++state.nextId, maintenance_key: args[0], recipient_id: args[1], responsible_id: args[1],
            last_maintenance: args[2], due_date: args[3], day: args[4], plan_name: args[5],
            button_name: args[6], category_name: args[7], responsible_name: args[8], kind: args[9], button_deleted: false,
          };
          state.notifications.push(row);
          return [{id: row.id}];
        }
        state.notifications.push({
          id: ++state.nextId, kind: args[0], recipient_id: Number(args[1]), responsible_id: args[2],
          responsible_name: args[3], maintenance_key: args[4], last_maintenance: args[5], due_date: args[6],
          day: '2026-12-07', plan_name: args[7], button_name: args[8], message: args[9],
          title: args[10], description: args[11], review_report_id: args[12], button_deleted: false,
        });
        return [];
      }
      if (s.startsWith('DELETE FROM')) {
        if (s.includes("kind='inspect'")) {
          state.notifications = state.notifications.filter(n => !(n.repair_id === args[0] && n.kind === 'inspect'));
        } else if (s.includes("kind='low_stock'") && s.includes('spare_part_id=$1')) {
          const removed = state.notifications.filter(n => n.kind === 'low_stock' && n.spare_part_id === args[0]);
          state.notifications = state.notifications.filter(n => !(n.kind === 'low_stock' && n.spare_part_id === args[0]));
          return removed.map(n => ({recipient_id: n.recipient_id}));
        } else if (s.includes('WHERE review_report_id=$1')) {
          state.notifications = state.notifications.filter(n => n.review_report_id !== args[0]);
        } else if (s.includes("kind IN ('alert','reminder','retry')")) {
          state.notifications = state.notifications.filter(n => !(n.maintenance_key === args[0] && ['alert', 'reminder', 'retry'].includes(n.kind)));
        }
        return [];
      }
    }
    if (s.includes('AS due')) {
      return [{due: '2027-03-07'}];
    }
    return [];
  };

  const db = {begin: async fn => fn({unsafe: q}), json: v => v};
  const table = (schema, name) => `"${schema}"."${name}"`;
  const tenant = () => 'tenant_' + COMPANY.replaceAll('-', '');
  const requireValue = (cond, msg, status = 400) => { if (!cond) throw new PublicError(msg, status); };
  let inbox;
  const spareParts = createSpareParts({
    db, q, table, tenant, requireValue,
    inbox: {touch: (...a) => inbox.touch(...a)},
  });
  let driveSeq = 0;
  const uploadedDriveIds = new Set();
  const mockDrive = async (_u, url, opts = {}) => {
    if (String(url).startsWith('/files/generateIds')) {
      const count = Number(new URL('https://x' + url).searchParams.get('count') || 1);
      const ids = Array.from({length: count}, () => `drive_img_${String(++driveSeq).padStart(6, '0')}`);
      return new Response(JSON.stringify({ids}), {status: 200, headers: {'Content-Type': 'application/json'}});
    }
    if (String(url).includes('/upload/drive/v3/files') && opts.method === 'POST') {
      const text = opts.body ? await opts.body.text() : '';
      const match = text.match(/"id":"([^"]+)"/);
      const id = match ? match[1] : `drive_img_${String(++driveSeq).padStart(6, '0')}`;
      uploadedDriveIds.add(id);
      return new Response(JSON.stringify({id}), {status: 200, headers: {'Content-Type': 'application/json'}});
    }
    if (String(url).startsWith('/files/') && String(url).includes('fields=id,trashed')) {
      const id = String(url).slice('/files/'.length).split('?')[0];
      if (!uploadedDriveIds.has(id) && !id.startsWith('drive_photo_')) {
        return new Response('{}', {status: 404});
      }
      return new Response(JSON.stringify({id, trashed: false}), {status: 200, headers: {'Content-Type': 'application/json'}});
    }
    return String(url).startsWith('/files/')
      ? new Response(new Uint8Array([255, 216, 1, 255, 217]), {status: 200, headers: {'Content-Type': 'image/jpeg'}})
      : new Response('{}', {status: 200});
  };
  inbox = createInbox({
    db, q, table, tenant, userId: async u => u.username === 'company_owner' ? 1 : Number(u.username.split('_').pop()),
    drive: mockDrive,
    credentials: async () => ({folders: {}}),
    requireValue, spareParts,
  });
  const repairs = createRepairs({
    db, q, table, tenant,
    drive: mockDrive,
    credentials: async () => ({folders: {}}),
    requireValue, PublicError, inbox,
    directory: async () => state.users,
    recipientKeyFor: () => 'user:4',
    spareParts,
  });
  return {state, spareParts, inbox, repairs};
}

test('spare parts CRUD, mandatory/optional rules, category sorting, and low_stock alert lifecycle', async () => {
  const {state, spareParts} = createSpareHarness();

  // Mandatory part requires stock + limit + always alert_enabled.
  await assert.rejects(
    spareParts.manage(ownerUser, 1, {name: 'Sello Mecánico', is_mandatory: true}),
    e => e.status === 400 && e.message.includes('stock definido'),
  );
  await assert.rejects(
    spareParts.manage(workerUser, 4, {name: 'Otro', is_mandatory: false}),
    e => e.status === 403,
  );

  // Create valve part (non-mandatory without stock) and motor part (mandatory with stock).
  const valveRes = await spareParts.manage(ownerUser, 1, {
    name: 'Empaquetadura', is_mandatory: false, category_id: CAT_VALVES, stock: null, min_stock: null, alert_enabled: false,
  });
  assert.equal(valveRes.part.stock, null);
  assert.equal(valveRes.part.stock_state, 'none');

  const motorRes = await spareParts.manage(ownerUser, 1, {
    name: 'Rodamiento SKF', code: 'SKF-6205', is_mandatory: true, category_id: CAT_MOTORS, stock: 5, min_stock: 2,
  });
  assert.equal(motorRes.part.stock, 5);
  assert.equal(state.notifications.filter(n => n.kind === 'low_stock').length, 0);

  // Category-first ordering: Motores comes before Válvulas despite alphabetical E < R.
  const sorted = await spareParts.list(workerUser, {category_id: CAT_MOTORS});
  assert.equal(sorted.parts[0].name, 'Rodamiento SKF');
  assert.equal(sorted.parts[0].category_match, true);
  assert.equal(sorted.parts[1].name, 'Empaquetadura');
  assert.equal(sorted.parts[1].category_match, false);

  // Lowering stock below min_stock fires low_stock notice once to all 3 active admins, and resets on restock.
  await spareParts.adjust(ownerUser, 1, motorRes.part.id, {mode: 'set', amount: 2});
  assert.equal(state.notifications.filter(n => n.kind === 'low_stock').length, 3);
  await spareParts.adjust(ownerUser, 1, motorRes.part.id, {mode: 'set', amount: 1});
  assert.equal(state.notifications.filter(n => n.kind === 'low_stock').length, 3);

  await spareParts.adjust(ownerUser, 1, motorRes.part.id, {mode: 'restock', amount: 5, note: 'Compra mensual'});
  const afterRestock = await spareParts.movements(ownerUser, motorRes.part.id);
  assert.equal(afterRestock.part.stock, 6);
  assert.equal(afterRestock.part.low_stock_alert_active, false);
  assert.equal(afterRestock.movements[0].type, 'restock');
  assert.equal(state.notifications.filter(n => n.kind === 'low_stock').length, 0, 'Restocking must clear stale low_stock alerts');

  // Re-trigger low_stock alerts before deleting to verify deletion also removes stale low_stock notifications.
  await spareParts.adjust(ownerUser, 1, motorRes.part.id, {mode: 'set', amount: 1});
  assert.equal(state.notifications.filter(n => n.kind === 'low_stock').length, 3);

  // parseUsedParts must reject duplicate entries whose merged sum exceeds MAX_PART_QUANTITY.
  assert.throws(
    () => spareParts.parseUsedParts([
      {spare_part_id: motorRes.part.id, quantity: 60000},
      {spare_part_id: motorRes.part.id, quantity: 60000},
    ]),
    /La cantidad por repuesto debe estar entre 1 y 100000/,
  );

  // Deleting a spare part with movements, maintenance usages, and low_stock notifications must succeed
  // (CASCADE movements, SET_NULL part usages, and delete stale low_stock alerts — matching PWA e11fd24).
  state.partUsages.push({
    id: 900, submission_id: null, repair_id: null, maintenance_key: MAINT_KEY,
    spare_part_id: motorRes.part.id, part_name: 'Rodamiento SKF', part_code: 'SKF-6205',
    category_name: 'Motores', is_mandatory: true, quantity: 1, stock_deducted: true, status: 'applied',
  });
  const delRes = await spareParts.manage(ownerUser, 1, {action: 'delete', id: motorRes.part.id});
  assert.equal(delRes.deleted, true);
  assert.equal(state.spareParts.some(p => p.id === motorRes.part.id), false);
  assert.equal(state.movements.some(m => m.spare_part_id === motorRes.part.id), false);
  assert.equal(state.partUsages.find(u => u.id === 900)?.spare_part_id, null);
  assert.equal(state.notifications.filter(n => n.kind === 'low_stock').length, 0);
});

test('inbox /changes generates own alerts, keeps primary admin in dual supervisors, and keeps stock deducted on reject (1389d97)', async () => {
  const {state, spareParts, inbox} = createSpareHarness();
  const partRes = await spareParts.manage(ownerUser, 1, {
    name: 'Grasa Litio', is_mandatory: true, category_id: CAT_MOTORS, stock: 5, min_stock: 1,
  });

  // Calling revision() (/inbox/changes) without snapshot() creates overdue alert and bumps revision!
  const revBefore = await inbox.revision(workerUser, 4, {ensureAlerts: false});
  const revAfter = await inbox.revision(workerUser, 4);
  assert.notEqual(revAfter, revBefore);

  const workerSnap = await inbox.snapshot(workerUser, 4);
  const alertItem = workerSnap.items.find(i => i.kind === 'alert');
  assert.ok(alertItem);
  assert.equal(alertItem.can_submit, true);
  assert.equal(alertItem.button_category_id, CAT_MOTORS);

  // Worker reserves report with 2 units of Grasa Litio -> stock MUST STAY 5 until confirm()!
  await inbox.reserve(workerUser, 4, alertItem.pk, {
    operation_id: OP_MAINT_1, title: 'Engrase', description: 'Aplicado en eje', photo_count: 0,
    used_parts: [{spare_part_id: partRes.part.id, quantity: 2}],
  });
  assert.equal(state.spareParts[0].stock, 5, 'Stock must NOT drop on inbox.reserve()');
  await inbox.confirm(workerUser, 4, OP_MAINT_1);
  assert.equal(state.spareParts[0].stock, 3, 'Stock MUST drop on inbox.confirm()');

  // Fixed primary admin (ownerUser, id=1) MUST receive review alongside adminTwo (id=2), NOT adminThree (id=3).
  const ownerSnap = await inbox.snapshot(ownerUser, 1);
  const adminTwoSnap = await inbox.snapshot(adminTwo, 2);
  const adminThreeSnap = await inbox.snapshot(adminThree, 3);
  assert.equal(ownerSnap.reviews.length, 1);
  assert.equal(adminTwoSnap.reviews.length, 1);
  assert.equal(adminThreeSnap.reviews.length, 0);
  assert.equal(ownerSnap.reviews[0].active_parts[0].quantity, 2);

  // AdminTwo rejects maintenance -> stock MUST STAY 3 (1389d97 rule!), status becomes 'applied', retry notice created.
  await inbox.decide(adminTwo, 2, ownerSnap.reviews[0].pk, 'reject');
  assert.equal(state.spareParts[0].stock, 3);
  assert.equal(state.partUsages[0].status, 'applied');
  assert.equal(state.movements.filter(m => m.movement_type === 'reversal').length, 0);

  // Worker resubmits from retry using 1 more unit, Owner accepts -> stock 2, used_parts saved to latest.
  const retrySnap = await inbox.snapshot(workerUser, 4);
  const retryItem = retrySnap.items.find(i => i.kind === 'retry');
  assert.ok(retryItem);
  await inbox.reserve(workerUser, 4, retryItem.pk, {
    operation_id: OP_MAINT_2, title: 'Engrase completo', description: 'Segunda pasada', photo_count: 0,
    used_parts: [{spare_part_id: partRes.part.id, quantity: 1}],
  });
  await inbox.confirm(workerUser, 4, OP_MAINT_2);
  const reviewSnap2 = await inbox.snapshot(ownerUser, 1);
  await inbox.decide(ownerUser, 1, reviewSnap2.reviews[0].pk, 'accept');
  assert.equal(state.spareParts[0].stock, 2);
  const confirmedSnap = await inbox.snapshot(workerUser, 4);
  const confirmedNotice = confirmedSnap.items.find(i => i.kind === 'confirmed');
  assert.equal(confirmedNotice.latest.used_parts[0].name, 'Grasa Litio');
  assert.equal(confirmedNotice.latest.used_parts[0].quantity, 1);
});

test('repair dual supervision, photo evidence access, stock retention on reject, and used_parts in history', async () => {
  const {state, spareParts, inbox, repairs} = createSpareHarness();
  const partRes = await spareParts.manage(ownerUser, 1, {
    name: 'Rodillo', is_mandatory: true, stock: 4, min_stock: 1,
  });
  state.repairs.push({
    id: REPAIR_ID, maintenance_key: MAINT_KEY, plan_key: 'plan-1', plan_name: 'Planta Central',
    button_name: 'Bomba Principal', piece: 'Rodamiento', defect: 'Vibración',
    assigned_by_id: 2, assignee_id: 4, assigner_name: 'Admin Dos', assignee_name: 'Trabajador Cuatro',
    status: 'open', attempt: 0, performed_on: null, title: '', description: '',
    maintenance_title: '', maintenance_description: '', maintenance_result: '',
    repair_feedback: '', maintenance_feedback: '',
  });
  state.evidences.push({id: 901, repair_id: REPAIR_ID, maintenance: false, drive_id: 'drive_photo_01'});

  await repairs.reserve(workerUser, 4, REPAIR_ID, {
    operation_id: OP_REPAIR_1, attempt: 0, title: 'Cambio rodillo', description: 'Instalado nuevo',
    performed_on: '2026-12-07', full_maintenance: false, photos: [],
    used_parts: [{spare_part_id: partRes.part.id, quantity: 2}],
  });
  assert.equal(state.spareParts[0].stock, 4, 'Stock must NOT drop on repairs.reserve()');
  await repairs.confirm(workerUser, 4, OP_REPAIR_1);
  assert.equal(state.spareParts[0].stock, 2, 'Stock MUST drop on repairs.confirm()');

  // Both Primary Admin (ownerUser, id=1) AND second button supervisor (adminTwo, id=2) get inspect notice and evidence access!
  const inspectUsers = state.notifications.filter(n => n.kind === 'inspect').map(n => n.recipient_id).sort();
  assert.deepEqual(inspectUsers, [1, 2]);
  const ownerSnap = await inbox.snapshot(ownerUser, 1);
  const ownerInspect = ownerSnap.items.find(i => i.kind === 'inspect');
  assert.equal(ownerInspect.repair.can_review_me, true);
  assert.equal(ownerInspect.repair.active_parts[0].quantity, 2);
  const ev = await repairs.evidence(ownerUser, 1, 901);
  assert.equal(ev.headers.get('Content-Type'), 'image/jpeg');

  // Primary admin rejects -> clears BOTH inspect notices AND keeps stock at 2 (not restored on reject).
  await repairs.review(ownerUser, 1, REPAIR_ID, {
    attempt: 1, repair_decision: 'reject', repair_feedback: 'Falta torque',
  });
  assert.equal(state.notifications.filter(n => n.kind === 'inspect').length, 0);
  assert.equal(state.spareParts[0].stock, 2);
  assert.equal(state.partUsages[0].status, 'applied');

  // Simulate done repair -> appears in history with used_parts.
  state.repairs[0].status = 'done';
  state.repairs[0].performed_on = '2026-12-07';
  const hist = await repairs.history(ownerUser, 1);
  assert.equal(hist.items[0].used_parts[0].name, 'Rodillo');
  assert.equal(hist.items[0].used_parts[0].quantity, 2);
});

test('inbox ensureOwnAlerts skips redundant transactions when today alerts already match', async () => {
  let txCount = 0;
  const queries = [];
  const q = async (sql, args = []) => {
    const s = sql.replace(/\s+/g, ' ').trim();
    queries.push(s);
    if (s.includes('information_schema.tables')) return [];
    if (s.includes('FROM "tenant_x"."mobileApp_pdfmarker" b JOIN')) {
      return [{
        maintenance_key: MAINT_KEY, button_name: 'Bomba 1', plan_name: 'Plano 1',
        last_maintenance: '2026-11-01', due_date: '2026-12-01', day: '2026-12-19',
        overdue: true, category_name: 'Motores',
      }];
    }
    if (s.includes('WHERE recipient_id=$1 AND NOT button_deleted AND maintenance_key = ANY($2::uuid[])')) {
      return [{
        maintenance_key: MAINT_KEY, kind: 'alert', day: '2026-12-19',
        last_maintenance: '2026-11-01', due_date: '2026-12-01',
      }];
    }
    if (s.includes('FROM "tenant_x"."mobileApp_maintenanceinboxstate"')) {
      return [{day: '2026-12-19', revision: 'rev-stable'}];
    }
    return [];
  };
  const db = {
    begin: async fn => {
      txCount += 1;
      return fn({unsafe: q});
    },
    json: v => v,
  };
  const inbox = createInbox({
    db, q, table: (s, t) => `"${s}"."${t}"`, tenant: () => 'tenant_x',
    userId: async () => 4, drive: async () => ({ok: true, json: async () => ({})}),
    credentials: async () => ({folders: {}}),
    requireValue: (c, m, st = 400) => { if (!c) throw Object.assign(new Error(m), {status: st}); },
  });
  const rev = await inbox.revision(workerUser, 4);
  assert.equal(txCount, 0, 'Already up-to-date alerts must not open per-button transactions');
  assert.ok(queries.some(s => s.includes('maintenance_key = ANY($2::uuid[])')));
  assert.ok(rev.endsWith(':2026-12-19:rev-stable'));
});

test('maintenance photo upload stores array drive_images, defers stock deduction, retries cleanly, and heals abandoned uploading rows', async () => {
  const {state, spareParts, inbox} = createSpareHarness();
  const partRes = await spareParts.manage(ownerUser, 1, {
    name: 'Sello', is_mandatory: true, category_id: CAT_MOTORS, stock: 5, min_stock: 1,
  });
  const snap = await inbox.snapshot(workerUser, 4);
  const alertItem = snap.items.find(i => i.kind === 'alert');
  assert.ok(alertItem);

  // 1. Seed a legacy stuck uploading row with double-encoded drive_images string and deducted stock.
  state.spareParts[0].stock = 4;
  state.submissions.push({
    id: 20, maintenance_key: MAINT_KEY, submitted_by_id: 4, status: 'uploading', stale: true,
    created_at: '2026-12-01T12:00:00Z', last_maintenance: '2026-09-01', due_date: '2026-12-01',
    plan_name: 'Planta Central', button_name: 'Bomba Principal', responsible_name: 'Trabajador Cuatro',
    title: 'Viejo', description: '', drive_images: '["drive_abc12345"]',
  });
  state.partUsages.push({
    id: 777, submission_id: 20, repair_id: null, maintenance_key: MAINT_KEY,
    spare_part_id: partRes.part.id, part_name: 'Sello', part_code: '', category_name: 'Motores',
    is_mandatory: true, quantity: 1, stock_deducted: true, status: 'reserved', created_by_id: 4,
  });

  // reserve() auto-heals the stuck uploading row, restores stock 4 -> 5, and stages WITHOUT deducting stock!
  await inbox.reserve(workerUser, 4, alertItem.pk, {
    operation_id: OP_MAINT_1, title: 'Con foto', description: 'Intento 1', photo_count: 1,
    used_parts: [{spare_part_id: partRes.part.id, quantity: 2}],
  });
  assert.equal(state.submissions.some(s => s.id === 20), false, 'Stuck uploading row must be cleaned');
  assert.equal(state.spareParts[0].stock, 5, 'Prematurely deducted stock must be restored and new reserve must NOT deduct');
  assert.equal(state.partUsages.find(u => u.id === 777).status, 'restored');

  // 2. Retry with a new operation_id BEFORE confirming succeeds without 409/423 and still keeps stock at 5.
  await inbox.reserve(workerUser, 4, alertItem.pk, {
    operation_id: OP_MAINT_2, title: 'Con foto 2', description: 'Intento 2', photo_count: 1,
    used_parts: [{spare_part_id: partRes.part.id, quantity: 2}],
  });
  assert.equal(state.operations.get(OP_MAINT_1).state, 'conflict');
  assert.equal(state.spareParts[0].stock, 5, 'Stock must remain 5 until confirm()');

  // 3. Upload JPEG with charset param and no content-length header -> succeeds (no 404).
  const req = new Request('https://example.test/upload', {
    method: 'PUT',
    headers: {'content-type': 'image/jpeg; charset=binary'},
    body: new Uint8Array([255, 216, 255, 224, 1, 2, 3]),
  });
  const uploadRes = await inbox.upload(workerUser, OP_MAINT_2, 1, req);
  assert.equal(uploadRes.saved, true);
  assert.equal(state.spareParts[0].stock, 5, 'Stock must remain 5 after upload before confirm()');

  // 4. Confirm inserts pending submission with JSON array drive_images, deducts stock 5 -> 3, and notifies supervisors.
  const confirmRes = await inbox.confirm(workerUser, 4, OP_MAINT_2);
  assert.equal(confirmRes.committed, true);
  assert.equal(state.spareParts[0].stock, 3);
  const created = state.submissions.find(s => s.status === 'pending');
  assert.ok(created && Array.isArray(created.drive_images) && created.drive_images.length === 1);
  assert.ok(state.notifications.some(n => n.kind === 'review' && n.review_report_id === created.id));
});
