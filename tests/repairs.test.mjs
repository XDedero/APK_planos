import test from 'node:test';
import assert from 'node:assert/strict';
import {webcrypto, createHash} from 'node:crypto';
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
const REPAIR_ID = '11111111-1111-4111-8111-111111111111';
const MAINT_KEY = '22222222-2222-4222-8222-222222222222';
const OP_ID = '33333333-3333-4333-8333-333333333333';

const ownerUser = {
  company_id: COMPANY, principal_id: 'owner:1', username: 'company_owner',
  first_name: 'Owner', last_name: 'Uno', role: 'administrator', primary_administrator: true,
};
const adminTwo = {
  company_id: COMPANY, principal_id: 'member:2', username: 'company_member_2',
  first_name: 'Admin', last_name: 'Dos', role: 'administrator', primary_administrator: false,
};
const workerUser = {
  company_id: COMPANY, principal_id: 'member:3', username: 'company_member_3',
  first_name: 'Trabajador', last_name: 'Tres', role: 'worker', primary_administrator: false,
};

function createHarness() {
  const state = {
    users: [
      {id: 1, username: 'company_owner', first_name: 'Owner', last_name: 'Uno', is_active: true, role: 'administrator', primary_administrator: true, rut: '1-9'},
      {id: 2, username: 'company_member_2', first_name: 'Admin', last_name: 'Dos', is_active: true, role: 'administrator', primary_administrator: false, rut: '2-7'},
      {id: 3, username: 'company_member_3', first_name: 'Trabajador', last_name: 'Tres', is_active: true, role: 'worker', primary_administrator: false, rut: '3-5'},
      {id: 4, username: 'company_member_4', first_name: 'Viewer', last_name: 'Cuatro', is_active: true, role: 'viewer', primary_administrator: false, rut: '4-3'},
    ],
    pdfplans: [],
    pdfmarkers: [],
    liveStates: new Map(),
    repairs: [],
    resolved: new Set(),
    evidences: [],
    partUsages: [],
    notifications: [],
    latest: new Map(),
    projects: [],
    operations: new Map(),
    inboxStates: new Map(),
    driveCalls: [],
    driveFiles: new Map(),
    nextId: 100,
  };

  const recipientKeyFor = (companyId, row) => {
    if (row.username === 'company_owner' || row.primary_administrator) return 'admin:' + companyId;
    if (row.username.startsWith('company_member_')) return 'user:' + row.username.slice('company_member_'.length);
    return String(row.id);
  };

  const q = async (sql, args = []) => {
    const s = sql.replace(/\s+/g, ' ').trim();
    if (s.includes('information_schema.tables')) return [{ok: 1}];
    if (s.includes('information_schema.columns')) {
      if (s.includes("table_name='mobileApp_pdfplan'") && s.includes("column_name='auto_save'")) {
        return state.hasPlanAutoSave ? [{column_name: 'auto_save'}] : [];
      }
      return [{column_name: 'sector_id'}, {column_name: 'maintenance_defects'}];
    }
    if (s.startsWith('SELECT to_char(') && s.includes('AS today')) {
      if (s.includes('AS limit_day')) return [{today: '2026-12-07', limit_day: '2026-12-09'}];
      return [{today: '2026-12-07'}];
    }
    if (s.includes('AS primary FROM') && s.includes('auth_user')) {
      const u = state.users.find(row => row.id === args[0]);
      return u ? [{primary: Boolean(u.primary_administrator || u.username === 'company_owner')}] : [];
    }
    if (s.startsWith('SELECT id FROM') && s.includes('auth_user')) {
      const u = state.users.find(row => row.username === args[0] && row.is_active);
      return u ? [{id: u.id}] : [];
    }
    if (s.includes('FROM "tenant_') && s.includes('mobileApp_pdfplan"') && s.includes('WHERE cloud_key=$1 OR')) {
      const p = state.pdfplans.find(row => row.cloud_key === args[0] || (row.cloud_origin === args[1] && !row.draft_of_id));
      return p ? [{ ...p, source: p.source || '', has_saved: Boolean(p.has_saved) }] : [];
    }
    if (s.startsWith('SELECT id, page, x, y, label')) {
      return state.pdfmarkers.filter(m => m.plan_id === args[0]);
    }
    if (s.includes('SELECT DISTINCT b.maintenance_key::text AS mk')) {
      return state.pdfmarkers
        .filter(m => (args[0] || []).includes(m.maintenance_key))
        .map(m => ({mk: m.maintenance_key}));
    }
    if (s.startsWith('INSERT INTO') && s.includes('mobileApp_pdfplan"')) {
      const hasAutoSave = s.includes('auto_save');
      const p = {
        id: ++state.nextId, name: args[0], size: args[1], pages: args[2], imported_by_id: args[3],
        cloud_key: args[4], cloud_origin: '', cloud_workbook_version: args[5],
        owner_username: args[6], display_settings: args[7], sectors: args[8],
        auto_save: hasAutoSave ? Boolean(args[9]) : false,
        cloud_base_state: hasAutoSave ? args[10] : args[9],
        source: '', has_saved: false,
        draft_of_id: null,
      };
      state.pdfplans.push(p);
      return [{id: p.id}];
    }
    if (s.startsWith('INSERT INTO') && s.includes('mobileApp_liveplanstate"')) {
      const planId = args[0];
      const prev = state.liveStates.get(planId);
      const nextRev = prev ? prev.revision + 1 : 1;
      state.liveStates.set(planId, {pdf_plan_id: planId, revision: nextRev, archived_revision: nextRev, editor_id: args[1]});
      return [];
    }
    if (s.startsWith('UPDATE') && s.includes('mobileApp_pdfplan"')) {
      const p = state.pdfplans.find(row => row.id === args[0]);
      if (p) Object.assign(p, {
        cloud_key: args[1], cloud_origin: args[2], name: args[4], owner_username: args[5],
        ...(s.includes('auto_save=') ? {auto_save: Boolean(args[10])} : {}),
      });
      return [];
    }
    if (s.startsWith('DELETE FROM') && s.includes('mobileApp_pdfmarker"')) {
      state.pdfmarkers = state.pdfmarkers.filter(m => m.plan_id !== args[0]);
      return [];
    }
    if (s.includes('mobileApp_buttoncategory"')) {
      state.categories = state.categories || new Map();
      if (s.startsWith('INSERT INTO')) {
        for (let i = 0; i < args.length; i += 2) {
          const cid = args[i], cname = args[i + 1];
          if (!state.categories.has(cid)) state.categories.set(cid, {id: cid, name: cname});
        }
        return [];
      }
      if (s.startsWith('SELECT id::text AS id')) {
        const ids = new Set((args[0] || []).map(x => String(x).toLowerCase()));
        const names = new Set((args[1] || []).map(x => String(x).toLowerCase()));
        return [...state.categories.values()]
          .filter(c => ids.has(String(c.id).toLowerCase()) || names.has(c.name.toLowerCase()))
          .map(c => ({id: c.id, lname: c.name.toLowerCase()}));
      }
    }
    if (s.startsWith('INSERT INTO') && s.includes('mobileApp_pdfmarker"')) {
      const colMatch = s.match(/mobileApp_pdfmarker"\(([^)]+)\)/);
      const stride = colMatch ? colMatch[1].split(',').length : 32;
      for (let offset = 0; offset < args.length; offset += stride) {
        const m = {
          id: ++state.nextId, plan_id: args[offset + 0], page: args[offset + 1], x: args[offset + 2], y: args[offset + 3], label: args[offset + 4],
          sheet_name: args[offset + 5], category_id: args[offset + 7], button_creator: args[offset + 22], last_maintenance: args[offset + 23], maintenance_interval: args[offset + 24],
          maintenance_key: args[offset + 25], maintenance_unit: args[offset + 26], next_maintenance: args[offset + 27],
          maintenance_responsibles: args[offset + 28], maintenance_supervisors: args[offset + 29],
          sector_id: stride > 30 ? args[offset + 30] : null, maintenance_defects: stride > 31 ? args[offset + 31] : [],
        };
        state.pdfmarkers.push(m);
      }
      return [];
    }
    if (s.startsWith('SELECT id::text AS id FROM') && s.includes('mobileApp_resolveddefect"')) {
      return [...state.resolved].map(id => ({id}));
    }
    if (s.startsWith('INSERT INTO') && s.includes('mobileApp_resolveddefect"')) {
      state.resolved.add(args[0]);
      return [];
    }
    if (s.startsWith('SELECT id::text AS id, maintenance_key::text')) {
      return state.repairs.filter(r => r.status !== 'done').map(r => ({id: r.id, maintenance_key: r.maintenance_key}));
    }
    if (s.includes('mobileApp_maintenanceinboxstate"')) {
      if (s.startsWith('INSERT INTO')) {
        state.inboxStates.set(String(args[0]), args[1]);
        return [];
      }
      return [{day: '2026-12-07', revision: state.inboxStates.get(String(args[0])) || ''}];
    }
    if (s.includes('mobileApp_maintenancesubmission"')) {
      state.submissions = state.submissions || [];
      if (s.includes("status IN ('uploading','pending') FOR UPDATE")) {
        return state.submissions.filter(sub => sub.maintenance_key === args[0] && ['uploading', 'pending'].includes(sub.status));
      }
      if (s.includes("status='pending' LIMIT 1 FOR UPDATE")) {
        return state.submissions.filter(sub => sub.maintenance_key === args[0] && sub.status === 'pending').slice(0, 1);
      }
      if (s.startsWith('DELETE FROM')) {
        state.submissions = state.submissions.filter(sub => sub.id !== args[0]);
        return [];
      }
      if (s.startsWith('UPDATE') && s.includes("status='cleanup'")) {
        const sub = state.submissions.find(row => row.id === args[0]);
        if (sub) sub.status = 'cleanup';
        return [];
      }
      return [];
    }
    if (s.includes('mobileApp_latestmaintenance"') && !s.includes('mobileApp_maintenancenotification"')) {
      if (s.startsWith('DELETE FROM')) {
        state.latest.delete(args[0]);
        return [];
      }
      if (s.startsWith('INSERT INTO')) {
        state.latest.set(args[0], {maintenance_key: args[0], title: args[1], description: args[2], performed_on: args[3]});
        return [];
      }
      if (s.includes('WHERE maintenance_key=$1::uuid AND performed_on > $2::date')) {
        const l = state.latest.get(args[0]);
        return l && l.performed_on > args[1] ? [{ok: 1}] : [];
      }
      if (s.includes('JOIN keys')) {
        return [...state.latest.values()];
      }
      return [...state.latest.values()];
    }
    if (s.includes('mobileApp_defectrepair"') && !s.includes('mobileApp_maintenancenotification"')) {
      if (s.includes('WHERE maintenance_key=$1::uuid FOR UPDATE') && s.includes('defectrepair')) {
        return state.repairs.filter(r => r.maintenance_key === args[0]);
      }
      if (s.includes('WHERE id = ANY($1::uuid[]) OR maintenance_key=$2::uuid')) {
        return state.repairs.filter(r => (args[0] || []).includes(r.id) || r.maintenance_key === args[1]);
      }
      if (s.includes('WHERE id = ANY($1::uuid[]) FOR UPDATE')) {
        return state.repairs.filter(r => (args[0] || []).includes(r.id));
      }
      if (s.includes('WHERE id = ANY($1::uuid[]) AND status <>')) {
        return state.repairs.filter(r => args[0].includes(r.id) && r.status !== 'done');
      }
      if (s.includes('WHERE id = ANY($1::uuid[]) LIMIT 1')) {
        return state.repairs.filter(r => args[0].includes(r.id)).slice(0, 1);
      }
      if (s.includes('WHERE id = ANY($1::uuid[])')) {
        return state.repairs.filter(r => args[0].includes(r.id)).map(r => ({...r, pk: r.id}));
      }
      if (s.includes('WHERE plan_key=$1 AND status <>')) {
        return state.repairs.filter(r => r.plan_key === args[0] && r.status !== 'done');
      }
      if (s.includes("WHERE status='done'")) {
        return state.repairs.filter(r => r.status === 'done').map(r => ({...r, pk: r.id}));
      }
      if (s.startsWith('INSERT INTO')) {
        if (!state.repairs.some(r => r.id === args[0])) {
          state.repairs.push({
            id: args[0], maintenance_key: args[1], plan_key: args[2], plan_name: args[3], button_name: args[4],
            piece: args[5], defect: args[6], assigned_by_id: args[7], assignee_id: args[8],
            assigner_name: args[9], assignee_name: args[10], status: 'open', attempt: 0,
            performed_on: null, title: '', description: '', maintenance_title: '', maintenance_description: '',
            maintenance_result: '', repair_feedback: '', maintenance_feedback: '',
          });
        }
        return [];
      }
      if (s.includes('WHERE id=$1::uuid AND assignee_id=$2 FOR UPDATE') || s.includes('WHERE id=$1::uuid AND assignee_id=$2')) {
        if (s.includes('assigned_by_id IS DISTINCT FROM $2')) {
          return state.repairs.filter(r => r.id === args[0] && r.assignee_id === args[1] && r.assigned_by_id !== args[1] && r.status !== 'done');
        }
        return state.repairs.filter(r => r.id === args[0] && r.assignee_id === args[1]);
      }
      if (s.includes('WHERE id=$1::uuid FOR UPDATE') && !s.includes("status='done'")) {
        return state.repairs.filter(r => r.id === args[0]).map(r => ({...r, performed_day: r.performed_on}));
      }
      if (s.includes("WHERE id=$1::uuid AND status='done' FOR UPDATE")) {
        return state.repairs.filter(r => r.id === args[0] && r.status === 'done');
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
      if (s.startsWith('DELETE FROM')) {
        const repairId = args[0];
        const hasLinkedChild = state.notifications.some(n => n.repair_id === repairId)
          || state.evidences.some(e => e.repair_id === repairId)
          || state.partUsages.some(u => u.repair_id === repairId);
        if (hasLinkedChild) {
          const err = new Error('update or delete on table "mobileApp_defectrepair" violates foreign key constraint');
          err.code = '23503';
          throw err;
        }
        state.repairs = state.repairs.filter(r => r.id !== repairId);
        return [];
      }
    }
    if (s.includes('mobileApp_maintenancepartusage"')) {
      if (s.startsWith('UPDATE') && s.includes('SET repair_id=NULL')) {
        for (const usage of state.partUsages) {
          if (usage.repair_id === args[0]) usage.repair_id = null;
        }
        return [];
      }
      if (s.includes('WHERE repair_id = ANY($1::uuid[])')) {
        return state.partUsages.filter(u => args[0].includes(u.repair_id) && u.status === 'applied');
      }
      return [];
    }
    if (s.includes('mobileApp_repairevidence"')) {
      if (s.includes('WHERE repair_id = ANY($1::uuid[])')) {
        return state.evidences.filter(e => args[0].includes(e.repair_id)).map(e => ({pk: e.id, repair_id: e.repair_id, maintenance: e.maintenance}));
      }
      if (s.startsWith('INSERT INTO')) {
        state.evidences.push({id: ++state.nextId, repair_id: args[0], maintenance: args[1], drive_id: args[2]});
        return [];
      }
      if (s.startsWith('UPDATE') && s.includes('SET repair_id=NULL')) {
        const matching = state.evidences.filter(e => e.repair_id === args[0]);
        for (const e of matching) e.repair_id = null;
        return matching.map(e => ({id: e.id, drive_id: e.drive_id}));
      }
      if (s.startsWith('DELETE FROM')) {
        state.evidences = state.evidences.filter(e => e.id !== args[0]);
        return [];
      }
      if (s.includes('JOIN')) {
        const e = state.evidences.find(row => row.id === args[0]);
        const r = e && state.repairs.find(rep => rep.id === e.repair_id && rep.status === 'review');
        return e && r ? [{drive_id: e.drive_id, assignee_id: r.assignee_id, assigned_by_id: r.assigned_by_id, maintenance_key: r.maintenance_key}] : [];
      }
    }
    if (s.includes('mobileApp_devicepushdelivery"')) {
      return [];
    }
    if (s.includes('mobileApp_maintenancenotification"')) {
      if (s.startsWith('UPDATE') && s.includes('SET reply_to_id=NULL')) {
        return [];
      }
      if (s.startsWith('INSERT INTO')) {
        if (s.includes("VALUES ('inspect'")) {
          state.notifications.push({
            id: ++state.nextId, kind: 'inspect', repair_id: args[0], recipient_id: args[1],
            responsible_id: args[2], responsible_name: args[3], maintenance_key: args[4],
            day: args[5], plan_name: args[6], button_name: args[7], message: args[8],
            description: '', sender_name: '', title: '', button_deleted: false,
          });
        } else if (s.includes("VALUES ('general'")) {
          const title = s.includes("'Arreglo confirmado'") ? 'Arreglo confirmado' : 'Solicitud de arreglo eliminada';
          state.notifications.push({
            id: ++state.nextId, kind: 'general', repair_id: null, recipient_id: args[0],
            maintenance_key: args[1], day: args[2], plan_name: args[3], button_name: args[4],
            sender_name: args[5], message: args[6], title, description: '', button_deleted: false,
          });
        } else if (s.includes("VALUES ('confirmed'")) {
          state.notifications.push({
            id: ++state.nextId, kind: 'confirmed', repair_id: null, recipient_id: Number(args[0]), responsible_id: args[1],
            responsible_name: args[2], maintenance_key: args[3], last_maintenance: args[4], due_date: args[5],
            day: args[6], plan_name: args[7], button_name: args[8], message: args[9], button_deleted: false,
          });
        } else if (s.includes('ON CONFLICT DO NOTHING')) {
          const isReview = s.includes("VALUES ('review'");
          if (isReview) {
            state.notifications.push({
              id: ++state.nextId, kind: 'review', repair_id: null, maintenance_key: args[0],
              recipient_id: args[1], review_report_id: args[2], responsible_id: args[3],
              responsible_name: args[4], last_maintenance: args[5], due_date: args[6],
              plan_name: args[7], button_name: args[8], day: args[9], message: args[10],
              title: '', description: '', button_deleted: false,
            });
          } else {
            const exists = state.notifications.some(n =>
              n.maintenance_key === args[0] && n.recipient_id === args[1] && n.kind === args[9] && !n.button_deleted);
            if (!exists) {
              state.notifications.push({
                id: ++state.nextId, maintenance_key: args[0], recipient_id: args[1], responsible_id: args[1],
                last_maintenance: args[2], due_date: args[3], day: args[4],
                plan_name: args[5], button_name: args[6], category_name: args[7], responsible_name: args[8],
                kind: args[9], sender_name: '', message: '', title: '', description: '', button_deleted: false,
              });
            }
          }
        } else {
          state.notifications.push({
            id: ++state.nextId, kind: args[0], repair_id: args[1], recipient_id: args[2],
            maintenance_key: args[3], day: '2026-12-07',
            plan_name: args[4], button_name: args[5], sender_name: args[6], message: args[7],
            title: args[8], description: args[9], button_deleted: false,
          });
        }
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
      if (s.startsWith('UPDATE') && s.includes("kind='confirmed'")) {
        return [];
      }
      if (s.startsWith('DELETE FROM')) {
        if (s.includes('repair_id = ANY($1::uuid[])')) {
          const removed = state.notifications.filter(n => (args[0] || []).includes(n.repair_id));
          state.notifications = state.notifications.filter(n => !removed.includes(n));
          return removed.map(n => ({recipient_id: n.recipient_id}));
        } else if (s.includes('review_report_id=$1')) {
          const removed = state.notifications.filter(n => n.review_report_id === args[0]);
          state.notifications = state.notifications.filter(n => !removed.includes(n));
          return removed.map(n => ({recipient_id: n.recipient_id}));
        } else if (s.includes("kind='inspect'")) {
          state.notifications = state.notifications.filter(n => !(n.repair_id === args[0] && n.kind === 'inspect'));
        } else if (s.includes("kind='repair'")) {
          state.notifications = state.notifications.filter(n => !(n.repair_id === args[0] && n.kind === 'repair'));
        } else if (s.includes("kind='defect'") && s.includes('maintenance_key IS NULL') && !s.includes('id=$1')) {
          const removed = state.notifications.filter(n =>
            n.kind === 'defect' && n.maintenance_key == null && n.plan_name === args[0] && n.button_name === args[1]);
          state.notifications = state.notifications.filter(n => !removed.includes(n));
          return removed.map(n => ({recipient_id: n.recipient_id}));
        } else if (s.includes("kind='defect'")) {
          const removed = state.notifications.filter(n => {
            if (n.kind !== 'defect' || n.button_deleted) return false;
            if (s.includes('id=$1')) return n.id === args[0] || (n.maintenance_key === args[1] && n.title === args[2]);
            return (args.length >= 5 && n.maintenance_key === args[0] && n.title === args[1]);
          });
          state.notifications = state.notifications.filter(n => !removed.includes(n));
          return removed.map(n => ({recipient_id: n.recipient_id}));
        } else if (s.includes("WHERE n.kind='update'")) {
          const removed = state.notifications.filter(n => n.kind === 'update' && (!args.length || n.recipient_id === args[0]));
          state.notifications = state.notifications.filter(n => !removed.includes(n));
          return removed.map(n => ({recipient_id: n.recipient_id}));
        } else if (s.includes('WHERE repair_id=$1::uuid')) {
          state.notifications = state.notifications.filter(n => n.repair_id !== args[0]);
        } else if (s.includes('WHERE id=$1 AND recipient_id=$2')) {
          const idx = state.notifications.findIndex(n => n.id === args[0] && n.recipient_id === args[1]);
          if (idx < 0) return [];
          const [removed] = state.notifications.splice(idx, 1);
          return [{id: removed.id}];
        } else if (s.includes('WHERE n.id=$1 AND n.recipient_id=$2')) {
          const idx = state.notifications.findIndex(n => {
            if (n.id !== args[0] || n.recipient_id !== args[1]) return false;
            if (n.repair_id) {
              const r = state.repairs.find(rep => rep.id === n.repair_id);
              return r && r.status === 'done';
            }
            return n.button_deleted || !['alert', 'reminder', 'retry', 'review', 'defect'].includes(n.kind);
          });
          if (idx < 0) return [];
          const [removed] = state.notifications.splice(idx, 1);
          return [{id: removed.id}];
        } else if (s.includes("kind IN ('alert','reminder','retry')")) {
          const removed = state.notifications.filter(n => {
            if (n.maintenance_key !== args[0] || !['alert', 'reminder', 'retry'].includes(n.kind)) return false;
            if (s.includes('NOT (recipient_id = ANY($2::bigint[])')) {
              return !((args[1] || []).includes(n.recipient_id) && n.last_maintenance === args[2] && n.due_date === args[3]);
            }
            return true;
          });
          state.notifications = state.notifications.filter(n => !removed.includes(n));
          return removed.map(n => ({recipient_id: n.recipient_id}));
        } else if (s.includes('WHERE maintenance_key=$1::uuid')) {
          const removed = state.notifications.filter(n => n.maintenance_key === args[0]);
          state.notifications = state.notifications.filter(n => !removed.includes(n));
          return removed.map(n => ({recipient_id: n.recipient_id}));
        }
        return [];
      }
      if (s.startsWith('SELECT recipient_id FROM') && s.includes("kind='inspect'")) {
        return state.notifications
          .filter(n => n.repair_id === args[0] && n.kind === 'inspect')
          .map(n => ({recipient_id: n.recipient_id}));
      }
      if (s.startsWith('SELECT * FROM') && s.includes("kind='defect'")) {
        return state.notifications.filter(n => n.id === args[0] && n.kind === 'defect' && !n.button_deleted);
      }
      if (s.startsWith('SELECT * FROM') && s.includes('WHERE id=$1 AND recipient_id=$2')) {
        return state.notifications.filter(n => n.id === args[0] && n.recipient_id === args[1]);
      }
      if (s.startsWith('SELECT n.*, n.id AS pk')) {
        return state.notifications
          .filter(n => n.recipient_id === args[0] && n.kind !== 'update')
          .map(n => ({...n, pk: n.id, due_date: n.due_date || null, last_maintenance: n.last_maintenance || null, push_state: 'pending'}));
      }
    }
    if (s.includes('app_mobile.operations')) {
      if (s.startsWith('SELECT * FROM app_mobile.operations')) {
        const op = state.operations.get(args[0]);
        return op && op.company_id === args[1] && op.principal_id === args[2] ? [op] : [];
      }
      if (s.startsWith("UPDATE app_mobile.operations SET state='conflict'")) {
        for (const op of state.operations.values()) {
          if (op.entity === args[1] && op.kind === 'repair_report' && ['reserved', 'uploaded'].includes(op.state) && op.principal_id === args[2]) {
            op.state = 'conflict';
          }
        }
        return [];
      }
      if (s.startsWith('INSERT INTO app_mobile.operations')) {
        for (const existing of state.operations.values()) {
          if (existing.entity === args[3] && ['reserved', 'uploaded'].includes(existing.state)) {
            const err = new Error('duplicate live operation');
            err.code = '23505';
            throw err;
          }
        }
        state.operations.set(args[0], {
          id: args[0], company_id: args[1], principal_id: args[2], entity: args[3], kind: 'repair_report',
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
    if (s.includes('app_mobile.projects')) {
      if (s.startsWith('SELECT manifest FROM app_mobile.projects')) {
        const p = state.projects.find(row => row.company_id === args[0] && row.project_key === args[1]);
        return p ? [{manifest: p.manifest}] : [];
      }
      if (s.startsWith('UPDATE app_mobile.projects SET manifest=$3')) {
        const p = state.projects.find(row => row.company_id === args[0] && row.project_key === args[1]);
        if (p) p.manifest = structuredClone(args[2]);
        return [];
      }
    }
    if (s.includes('mobileApp_pdfmarker') && s.includes('b.maintenance_key=$1::uuid')) {
      const m = state.pdfmarkers.find(row => row.maintenance_key === args[0]);
      if (!m) return [];
      const p = state.pdfplans.find(row => row.id === m.plan_id);
      return [{...m, last_day: m.last_maintenance, due_day: m.next_maintenance, plan_name: p.name, imported_by_id: p.imported_by_id, owner_username: p.owner_username, plan_pk: p.id, kind: 'pdf', marker: 'pdfmarker'}];
    }
    if (s.includes('WHERE b.maintenance_key=$1::uuid FOR UPDATE') || s.includes('SELECT id, maintenance_defects FROM')) {
      if (s.includes('mobileApp_motor')) return [];
      return state.pdfmarkers.filter(m => m.maintenance_key === args[0]);
    }
    if (s.startsWith('UPDATE') && s.includes('mobileApp_pdfmarker" SET maintenance_defects=$2')) {
      const m = state.pdfmarkers.find(row => row.id === args[0]);
      if (m) m.maintenance_defects = structuredClone(args[1]);
      return [];
    }
    if (s.startsWith('UPDATE') && s.includes('mobileApp_pdfmarker" SET last_maintenance=$2')) {
      const m = state.pdfmarkers.find(row => row.id === args[0]);
      if (m) {
        m.last_maintenance = args[1];
        m.next_maintenance = args[2];
      }
      return [];
    }
    if (s.includes('FROM "tenant_') && s.includes('auth_user" u LEFT JOIN')) {
      return state.users.filter(u => u.is_active);
    }
    if (s.includes('mobileApp_planrole"')) return [];
    return [];
  };

  const db = {
    json: value => value,
    begin: async callback => callback({unsafe: q}),
  };
  const table = (schema, name) => `"${schema}"."${name}"`;
  const tenant = user => `tenant_${user.company_id.replaceAll('-', '')}`;
  const requireValue = (cond, msg, status = 400) => { if (!cond) throw new PublicError(msg, status); };
  const credentials = async () => ({folders: {pdf: 'pdf', excel: 'excel', originals: 'orig'}});
  const drive = async (_user, path, opts = {}) => {
    state.driveCalls.push({path, method: opts.method || 'GET'});
    if (path.startsWith('/files/generateIds')) {
      const count = Number(new URLSearchParams(path.split('?')[1]).get('count') || 1);
      return new Response(JSON.stringify({ids: Array.from({length: count}, (_, i) => `drivefile_${state.driveCalls.length}_${i}`)}), {status: 200});
    }
    if (path.includes('uploadType=multipart')) {
      const bodyText = await opts.body.text();
      const id = /"id":"([^"]+)"/.exec(bodyText)[1];
      state.driveFiles.set(id, {id, trashed: false});
      return new Response(JSON.stringify({id}), {status: 200});
    }
    if (path.includes('fields=id,trashed')) {
      const id = path.split('/')[2].split('?')[0];
      return new Response(JSON.stringify(state.driveFiles.get(id) || {id, trashed: false}), {status: 200});
    }
    if (path.includes('?alt=media')) {
      return new Response(new Uint8Array([255, 216, 1, 255, 217]), {status: 200, headers: {'Content-Type': 'image/jpeg'}});
    }
    if (opts.method === 'DELETE') {
      const id = path.split('/')[2];
      state.driveFiles.delete(id);
      return new Response(null, {status: 204});
    }
    return new Response('{}', {status: 200});
  };
  const directory = async () => state.users.filter(u => u.is_active).map(u => ({...u, recipient_key: recipientKeyFor(COMPANY, u)}));
  const userId = async user => state.users.find(u => u.username === user.username)?.id ?? null;

  const inbox = createInbox({db, q, table, tenant, userId, drive, credentials, requireValue});
  const repairs = createRepairs({db, q, table, tenant, drive, credentials, requireValue, PublicError, inbox, directory, recipientKeyFor});
  return {state, db, inbox, repairs, recipientKeyFor};
}

test('defect alerts, repair lifecycle, independent validation, and history deletion', async () => {
  const {state, db, inbox, repairs} = createHarness();
  const manifest = {
    format: 'motor-plan-project', version: 3, kind: 'pdf', name: 'Planta Norte',
    owner_username: 'company_owner', sectors: [], display_settings: {},
    markers: [{
      page: 1, x: 0.4, y: 0.5, label: 'Bomba 1', sheet: 'Bomba 1',
      maintenance_key: MAINT_KEY,
      maintenance_defects: [
        {key: 'Rodamiento', value: 'Ruido excesivo', urgency: 8.5, recipient: `user:2`, repair_id: REPAIR_ID},
        {key: 'Sello', value: 'Fuga menor', urgency: 3, recipient: ''},
      ],
    }],
  };
  const op = {entity: 'project_1', payload: {name: 'Planta Norte', owner_username: 'company_owner', manifest: structuredClone(manifest), pages: [{width: 600, height: 800}], files: {source: {size: 100}}}};

  await db.begin(tx => repairs.syncPublishedProject(ownerUser, tx, op, {source: {id: 'pdf_1'}, workbook: {id: 'wb_1'}}, 'rev_1'));
  state.projects.push({company_id: COMPANY, project_key: 'project_1', manifest: structuredClone(op.payload.manifest)});
  assert.equal(state.repairs.length, 1);
  assert.equal(state.repairs[0].id, REPAIR_ID);
  assert.equal(state.repairs[0].assignee_id, 2);
  // Expect both primary-admin defect alert (urgency > 7) and assignee repair notice with maintenance_key & title.
  const defNotice = state.notifications.find(n => n.kind === 'defect' && n.recipient_id === 1);
  const repNotice = state.notifications.find(n => n.kind === 'repair' && n.recipient_id === 2);
  assert.ok(defNotice && repNotice);
  assert.equal(defNotice.maintenance_key, MAINT_KEY);
  assert.equal(defNotice.title, 'Rodamiento');
  assert.equal(repNotice.maintenance_key, MAINT_KEY);
  assert.equal(repNotice.title, '');

  let snap2 = await inbox.snapshot(adminTwo, 2);
  assert.equal(snap2.items.length, 1);
  assert.equal(snap2.items[0].can_dismiss, false);
  assert.equal(snap2.items[0].can_decline_repair, false);
  assert.equal(snap2.items[0].repair.status, 'open');
  assert.match(snap2.events[0].id, /:open:0$/);
  await assert.rejects(inbox.dismiss(adminTwo, 2, snap2.items[0].pk), e => e.status === 404);
  // Ordinary admin cannot decline repair assigned by primary admin.
  await assert.rejects(repairs.decline(adminTwo, 2, REPAIR_ID), e => e.status === 403);

  // Worker cannot assign a repair.
  const badOp = {
    entity: 'project_2',
    payload: {
      name: 'Planta Dos', owner_username: 'company_member_3',
      pages: [{width: 600, height: 800}], files: {source: {size: 100}},
      manifest: {
        ...manifest, name: 'Planta Dos',
        markers: [{page: 1, x: 0.2, y: 0.2, label: 'M2', sheet: 'M2', maintenance_key: '44444444-4444-4444-8444-444444444444', maintenance_defects: [{key: 'Eje', value: 'Falla', urgency: 5, recipient: 'user:3', repair_id: '55555555-5555-4555-8555-555555555555'}]}],
      },
    },
  };
  await assert.rejects(db.begin(tx => repairs.syncPublishedProject(workerUser, tx, badOp, {source: {id: 'pdf_2'}, workbook: {id: 'wb_2'}}, 'rev_2')), e => e.status === 403);

  // Submit repair + full unscheduled maintenance with photos.
  await repairs.reserve(adminTwo, 2, REPAIR_ID, {
    operation_id: OP_ID, attempt: 0, title: 'Cambio rodamiento', description: 'Se cambió SKF 6205',
    performed_on: '2026-12-07', full_maintenance: true, maintenance_title: 'Mantención completa',
    maintenance_description: 'Limpieza general', photos: [{maintenance: false}, {maintenance: true}],
  });
  const jpeg = new Uint8Array([255, 216, 1, 2, 255, 217]);
  await repairs.upload(adminTwo, OP_ID, 1, new Request('https://example.test', {method: 'PUT', headers: {'Content-Type': 'image/jpeg', 'Content-Length': String(jpeg.length)}, body: jpeg}));
  await repairs.upload(adminTwo, OP_ID, 2, new Request('https://example.test', {method: 'PUT', headers: {'Content-Type': 'image/jpeg', 'Content-Length': String(jpeg.length)}, body: jpeg}));
  await repairs.confirm(adminTwo, 2, OP_ID);

  assert.equal(state.repairs[0].status, 'review');
  assert.equal(state.repairs[0].attempt, 1);
  assert.equal(state.evidences.length, 2);

  const snap1 = await inbox.snapshot(ownerUser, 1);
  const inspectNotice = snap1.items.find(i => i.kind === 'inspect');
  assert.ok(inspectNotice);
  assert.equal(inspectNotice.maintenance_key, MAINT_KEY);
  assert.equal(inspectNotice.responsible_id, 2);
  assert.equal(inspectNotice.responsible_name, 'Admin Dos');
  assert.equal(inspectNotice.repair.assigned_by_me, true);
  assert.equal(inspectNotice.repair.evidence.length, 2);

  const evRes = await repairs.evidence(ownerUser, 1, inspectNotice.repair.evidence[0].pk);
  assert.equal(evRes.headers.get('Content-Type'), 'image/jpeg');

  // Review: approve repair and approve unscheduled general maintenance.
  await repairs.review(ownerUser, 1, REPAIR_ID, {
    attempt: 1, repair_decision: 'accept', maintenance_decision: 'accept',
  });
  assert.equal(state.repairs[0].status, 'done');
  assert.ok(state.resolved.has(REPAIR_ID));
  assert.equal(state.latest.get(MAINT_KEY).title, 'Mantención completa');
  assert.equal(state.pdfmarkers[0].maintenance_defects.length, 1);
  assert.equal(state.projects[0].manifest.markers[0].maintenance_defects.length, 1);
  assert.equal(state.evidences.length, 0);

  snap2 = await inbox.snapshot(adminTwo, 2);
  assert.equal(snap2.items.find(i => i.kind === 'repair'), undefined);
  const doneNotice = snap2.items.find(i => i.kind === 'general' && i.title === 'Arreglo confirmado');
  assert.ok(doneNotice);
  assert.equal(doneNotice.maintenance_key, MAINT_KEY);
  assert.equal(doneNotice.plan_name, 'Planta Norte');
  assert.equal(doneNotice.button_name, 'Bomba 1');
  assert.equal(doneNotice.can_dismiss, true);
  await inbox.dismiss(adminTwo, 2, doneNotice.pk);

  const hist = await repairs.history(ownerUser, 1);
  assert.equal(hist.items.length, 1);
  assert.equal(hist.items[0].piece, 'Rodamiento');

  state.partUsages.push({
    id: 12, repair_id: REPAIR_ID, part_name: 'Rodamiento SKF', part_code: 'R-12',
    quantity: 1, category_name: 'Motores', is_mandatory: false, status: 'applied', stock_deducted: true,
  });
  await repairs.deleteHistory(ownerUser, 1, REPAIR_ID, {confirm: 'yes'});
  assert.equal(state.repairs.length, 0);
  assert.equal(state.partUsages.length, 1);
  assert.equal(state.partUsages[0].repair_id, null);
  assert.equal(state.partUsages[0].status, 'applied');
  assert.ok(state.resolved.has(REPAIR_ID));

  // Verify active defect cannot be dismissed, update notices are pruned/excluded, and confirmDefect removes siblings
  state.notifications.push(
    {id: 901, kind: 'update', recipient_id: 1, day: '2026-12-09', message: 'old update', button_deleted: false},
    {id: 902, kind: 'defect', recipient_id: 1, day: '2026-12-09', maintenance_key: MAINT_KEY, title: 'Eje', message: 'Urgencia 9/10 · Eje · B1', description: 'Desgaste', button_deleted: false},
    {id: 903, kind: 'defect', recipient_id: 2, day: '2026-12-09', maintenance_key: MAINT_KEY, title: 'Eje', message: 'Urgencia 9/10 · Eje · B1', description: 'Desgaste', button_deleted: false},
  );
  const snapDefect = await inbox.snapshot(ownerUser, 1);
  assert.equal(snapDefect.items.find(i => i.kind === 'update'), undefined);
  const dItem = snapDefect.items.find(i => i.pk === 902);
  assert.ok(dItem);
  assert.equal(dItem.can_dismiss, false);
  assert.equal(dItem.can_confirm_defect, true);
  await assert.rejects(inbox.dismiss(ownerUser, 1, 902), e => e.status === 404);
  await inbox.confirmDefect(ownerUser, 1, 902);
  assert.equal(state.notifications.some(n => n.id === 902 || n.id === 903), false);
});

test('declining assigned repair respects primary-admin protection and links general notice', async () => {
  const {state, db, inbox, repairs} = createHarness();
  state.users.push({
    id: 5, username: 'company_member_5', first_name: 'Admin', last_name: 'Cinco',
    is_active: true, role: 'administrator', primary_administrator: false, rut: '5-1',
  });
  const adminFive = {
    company_id: COMPANY, principal_id: 'member:5', username: 'company_member_5',
    first_name: 'Admin', last_name: 'Cinco', role: 'administrator', primary_administrator: false,
  };
  const manifest = {
    format: 'motor-plan-project', version: 3, kind: 'pdf', name: 'Planta Sur',
    owner_username: 'company_owner', sectors: [], display_settings: {},
    markers: [{
      page: 1, x: 0.4, y: 0.5, label: 'Motor X', sheet: 'Motor X',
      maintenance_key: MAINT_KEY,
      maintenance_defects: [{key: 'Bobina', value: 'Aislación baja', urgency: 6, recipient: 'user:2', repair_id: REPAIR_ID}],
    }],
  };
  const op = {entity: 'project_sur', payload: {name: 'Planta Sur', owner_username: 'company_owner', manifest: structuredClone(manifest), pages: [{width: 600, height: 800}], files: {source: {size: 100}}}};
  await db.begin(tx => repairs.syncPublishedProject(adminFive, tx, op, {source: {id: 'pdf_s'}, workbook: {id: 'wb_s'}}, 'rev_s'));
  state.projects.push({company_id: COMPANY, project_key: 'project_sur', manifest: structuredClone(op.payload.manifest)});

  // Worker cannot decline any repair.
  await assert.rejects(repairs.decline(workerUser, 3, REPAIR_ID), e => e.status === 403);

  // Ordinary admin CAN decline a repair assigned by another ordinary admin.
  const snap2 = await inbox.snapshot(adminTwo, 2);
  assert.equal(snap2.items[0].can_decline_repair, true);

  state.partUsages.push({
    id: 13, repair_id: REPAIR_ID, part_name: 'Bobina aux', part_code: 'B-13',
    quantity: 1, category_name: 'Motores', is_mandatory: false, status: 'restored', stock_deducted: true,
  });
  await repairs.decline(adminTwo, 2, REPAIR_ID);
  assert.equal(state.repairs.length, 0);
  assert.equal(state.partUsages[0].repair_id, null);
  assert.equal(state.pdfmarkers[0].maintenance_defects[0].repair_id, undefined);
  assert.equal(state.projects[0].manifest.markers[0].maintenance_defects[0].repair_id, undefined);
  const declineNotice = state.notifications.find(n => n.kind === 'general' && n.recipient_id === 5 && n.title === 'Solicitud de arreglo eliminada');
  assert.ok(declineNotice);
  assert.equal(declineNotice.maintenance_key, MAINT_KEY);
  assert.equal(declineNotice.plan_name, 'Planta Sur');
  assert.equal(declineNotice.button_name, 'Motor X');

  // Primary admin CAN decline a repair assigned by an ordinary admin.
  const repOwnerId = '66666666-6666-4666-8666-666666666666';
  const ownerManifest = structuredClone(manifest);
  ownerManifest.markers[0].maintenance_defects = [{key: 'Tapa', value: 'Fisura', urgency: 5, recipient: `admin:${COMPANY}`, repair_id: repOwnerId}];
  const op2 = {entity: 'project_sur', payload: {name: 'Planta Sur', owner_username: 'company_owner', manifest: ownerManifest, pages: [{width: 600, height: 800}], files: {source: {size: 100}}}};
  await db.begin(tx => repairs.syncPublishedProject(adminFive, tx, op2, {source: {id: 'pdf_s'}, workbook: {id: 'wb_s'}}, 'rev_s2'));
  const ownerSnap = await inbox.snapshot(ownerUser, 1);
  assert.equal(ownerSnap.items.find(i => i.repair_id === repOwnerId)?.can_decline_repair, true);
  await repairs.decline(ownerUser, 1, repOwnerId);
  assert.equal(state.repairs.length, 0);
});

test('syncPublishedProject writes auto_save and bumps mobileApp_liveplanstate when auto_save column exists', async () => {
  const {state, db, repairs} = createHarness();
  state.hasPlanAutoSave = true;
  const manifest = {
    format: 'motor-plan-project', version: 3, kind: 'pdf', name: 'Planta Live',
    owner_username: 'company_owner', auto_save: true, sectors: [], display_settings: {}, markers: [],
  };
  const op = {entity: 'project_live', payload: {name: 'Planta Live', owner_username: 'company_owner', manifest, pages: [{width: 600, height: 800}], files: {source: {size: 100}}}};
  await db.begin(tx => repairs.syncPublishedProject(ownerUser, tx, op, {source: {id: 'pdf_l'}, workbook: {id: 'wb_l'}}, 'rev_l'));
  assert.equal(state.pdfplans[0].auto_save, true);
  assert.equal(state.liveStates.get(state.pdfplans[0].id).revision, 1);

  manifest.auto_save = false;
  await db.begin(tx => repairs.syncPublishedProject(ownerUser, tx, op, {source: {id: 'pdf_l'}, workbook: {id: 'wb_l'}}, 'rev_l2'));
  assert.equal(state.pdfplans[0].auto_save, true);
  assert.equal(state.liveStates.get(state.pdfplans[0].id).revision, 2);
});

test('dropped DXF schema works without cad_plan_id or mobileApp_plan/motor tables', async () => {
  const queries = [];
  const pdfPlans = [{
    id: 10, cloud_key: 'project_nodxf', cloud_origin: 'pdf_nodxf', workbook_id: 55,
    name: 'Plano Sin DXF', owner_username: 'company_owner', draft_of_id: null,
  }];
  const insertedMarkers = [];
  const insertedPlans = [];
  const updatedBaseStates = [];
  const exec = async (sql, args = []) => {
    const s = sql.replace(/\s+/g, ' ').trim();
    queries.push(s);
    if (s.includes('mobileApp_motor') || s.includes('mobileApp_plan"') || s.includes('mobileApp_planrole_cad_plans')) {
      throw new Error(`Unexpected query against dropped DXF table: ${s}`);
    }
    if (s.includes('cad_plan_id')) {
      throw new Error(`Unexpected reference to dropped cad_plan_id column: ${s}`);
    }
    if (s.includes('information_schema.tables')) {
      if (args[1] === 'mobileApp_liveplanstate' || args[1] === 'mobileApp_pdfplan' || args[1] === 'mobileApp_pdfmarker' || args[1] === 'mobileApp_defectrepair') {
        return [{ ok: 1 }];
      }
      return [];
    }
    if (s.includes('information_schema.columns')) return [{ column_name: 'auto_save' }, { column_name: 'sector_id' }];
    if (s.startsWith('SELECT id, cloud_key, workbook_id')) return pdfPlans;
    if (s.startsWith('UPDATE') && s.includes('mobileApp_pdfplan"')) {
      updatedBaseStates.push(args[11]);
      return [];
    }
    if (s.startsWith('SELECT id, page, x, y, label')) return [];
    if (s.startsWith('SELECT id FROM') && s.includes('auth_user')) return [{ id: 1 }];
    if (s.includes('mobileApp_buttoncategory')) return [{ id: '44444444-4444-4444-8444-444444444444' }];
    if (s.startsWith('INSERT INTO') && s.includes('mobileApp_pdfmarker"')) {
      insertedMarkers.push({ sheet: args[5], workbook_id: args[6] });
      return [];
    }
    if (s.includes('FROM') && s.includes('mobileApp_planrole"')) {
      return [{ id: 1, all_plans: false, can_view: true }];
    }
    if (s.includes('mobileApp_defectrepair"') && s.includes("status='done'")) {
      return [{ id: REPAIR_ID, assignee_id: 3, plan_key: 'project_nodxf', piece: 'Sello' }];
    }
    if (s.startsWith('SELECT to_char(') && s.includes('AS day')) return [{ day: '2026-12-07', revision: 'rev-1' }];
    if (s.includes('planrole_pdf_plans')) return [{ cloud_key: 'project_nodxf' }];
    return [];
  };
  const dbMock = { begin: async fn => fn({ unsafe: exec }), json: v => v };
  const inbox = createInbox({
    q: exec, db: dbMock, table: (s, t) => `"${s}"."${t}"`,
    tenant: () => 'tenant_' + COMPANY.replaceAll('-', ''), userId: async () => 1,
    drive: async () => ({ ok: true }), credentials: async () => ({ folders: {} }),
    requireValue: (ok, msg, st = 400) => { if (!ok) throw new PublicError(msg, st); },
  });
  const repairs = createRepairs({
    db: dbMock, q: exec, table: (s, t) => `"${s}"."${t}"`,
    tenant: () => 'tenant_' + COMPANY.replaceAll('-', ''), drive: async () => ({ ok: true }),
    credentials: async () => ({ folders: {} }), requireValue: (ok, msg, st = 400) => { if (!ok) throw new PublicError(msg, st); },
    PublicError, inbox, directory: async () => [], recipientKeyFor: () => 'user:3',
  });

  const manifest = {
    format: 'motor-plan-project', version: 3, kind: 'pdf', name: 'Plano Sin DXF',
    owner_username: 'company_owner', auto_save: true, sectors: [], display_settings: {},
    markers: [{ page: 1, x: 0.25, y: 0.35, label: 'B1', sheet: 'Hoja1' }],
  };
  const op = {
    entity: 'project_nodxf',
    payload: { name: 'Plano Sin DXF', owner_username: 'company_owner', manifest, pages: [{ width: 600, height: 800 }], files: { source: { size: 100 } } },
  };
  await exec('SELECT 1', []); // warmup
  await repairs.syncPublishedProject(ownerUser, { unsafe: exec }, op, { source: { id: 'pdf_nodxf' }, workbook: { id: 'wb_nodxf' } }, 'rev1');
  assert.equal(insertedMarkers.length, 1);
  assert.equal(insertedMarkers[0].workbook_id, 55);
  assert.equal(updatedBaseStates.length, 1);
  assert.equal(updatedBaseStates[0].mobile_workbook.excel_id, 'wb_nodxf');

  const hist = await repairs.history(workerUser, 3);
  assert.equal(hist.items.length, 1);

  const snap = await inbox.snapshot(workerUser, 3);
  assert.ok(Array.isArray(snap.items));
});

test('syncPublishedProject keeps cloud_origin empty for source-less stubs and preserves it for real PWA plans', async () => {
  const {state, db, repairs} = createHarness();
  state.hasPlanAutoSave = true;
  const manifest = {
    format: 'motor-plan-project', version: 3, kind: 'pdf', name: 'Nuevo Desde APK',
    owner_username: 'company_owner', auto_save: true, sectors: [], display_settings: {}, markers: [],
  };
  const op = {entity: 'project_stub_test', payload: {name: 'Nuevo Desde APK', owner_username: 'company_owner', manifest, pages: [{width: 600, height: 800}], files: {source: {size: 100}}}};
  await db.begin(tx => repairs.syncPublishedProject(ownerUser, tx, op, {source: {id: 'pdf_stub_1'}, workbook: {id: 'wb_stub_1'}}, 'rev_1'));
  assert.equal(state.pdfplans[0].cloud_origin, '');
  assert.equal(state.pdfplans[0].cloud_key, 'project_stub_test');

  // Simulate an old broken ghost row with source='' and stale cloud_origin='pdf_stub_1'.
  state.pdfplans[0].cloud_origin = 'pdf_stub_1';
  await db.begin(tx => repairs.syncPublishedProject(ownerUser, tx, op, {source: {id: 'pdf_stub_1'}, workbook: {id: 'wb_stub_1'}}, 'rev_2'));
  assert.equal(state.pdfplans[0].cloud_origin, '');

  // When a real source exists in PWA, cloud_origin is preserved.
  state.pdfplans[0].source = 'plans/real.pdf';
  await db.begin(tx => repairs.syncPublishedProject(ownerUser, tx, op, {source: {id: 'pdf_stub_1'}, workbook: {id: 'wb_stub_1'}}, 'rev_3'));
  assert.equal(state.pdfplans[0].cloud_origin, 'pdf_stub_1');
});

test('syncPublishedProject deduplicates categories and batches mobileApp_pdfmarker inserts', async () => {
  const {state, db, repairs} = createHarness();
  const catId = '44444444-4444-4444-8444-444444444444';
  const markers = Array.from({length: 10}, (_, i) => ({
    page: 1, x: 0.1 + i * 0.05, y: 0.25, label: `M${i + 1}`, sheet: `Hoja ${i + 1}`,
    category_id: catId, category_name: 'Motores',
  }));
  const manifest = {
    format: 'motor-plan-project', version: 3, kind: 'pdf', name: 'Batch Test',
    owner_username: 'company_owner', auto_save: true, sectors: [], display_settings: {}, markers,
  };
  const op = {entity: 'project_batch_sync', payload: {name: 'Batch Test', owner_username: 'company_owner', manifest, pages: [{width: 600, height: 800}], files: {source: {size: 100}}}};
  const seenSql = [];
  const origBegin = db.begin;
  await origBegin(async tx => {
    const spyTx = {unsafe: (sql, args) => { seenSql.push({sql: sql.replace(/\s+/g, ' ').trim(), args}); return tx.unsafe(sql, args); }};
    await repairs.syncPublishedProject(ownerUser, spyTx, op, {source: {id: 'pdf_b1'}, workbook: {id: 'wb_b1'}}, 'rev_b1');
  });
  const catInserts = seenSql.filter(e => e.sql.startsWith('INSERT INTO') && e.sql.includes('mobileApp_buttoncategory"'));
  const catSelects = seenSql.filter(e => e.sql.startsWith('SELECT id::text AS id') && e.sql.includes('mobileApp_buttoncategory"'));
  const markerInserts = seenSql.filter(e => e.sql.startsWith('INSERT INTO') && e.sql.includes('mobileApp_pdfmarker"'));
  assert.equal(catInserts.length, 1);
  assert.equal(catInserts[0].args.length, 2);
  assert.equal(catSelects.length, 1);
  assert.equal(markerInserts.length, 1);
  assert.equal(state.pdfmarkers.length, 10);
  assert.ok(state.pdfmarkers.every(m => m.category_id === catId));
});

test('syncPublishedProject writes drive_checksums, drive_pair, and modifiedTime-based cloud_workbook_version', async () => {
  const {state, db, repairs} = createHarness();
  const manifest = {
    format: 'motor-plan-project', version: 3, kind: 'pdf', name: 'Drive Meta Plan',
    owner_username: 'company_owner', auto_save: true, sectors: [], display_settings: {}, markers: [],
  };
  const op = {
    entity: 'project_drive_meta',
    payload: {
      name: 'Drive Meta Plan', owner_username: 'company_owner', manifest,
      pages: [{width: 600, height: 800}],
      files: {
        source: {size: 100, sha256: 'a'.repeat(64)},
        workbook: {size: 200, sha256: 'b'.repeat(64), md5: 'c'.repeat(32)},
      },
    },
  };
  const files = {
    source: {id: 'pdf_dm', version: '11', sha256Checksum: 'A'.repeat(64)},
    workbook: {id: 'wb_dm', version: '22', sha256Checksum: 'B'.repeat(64), md5Checksum: 'C'.repeat(32), modifiedTime: '2026-12-28T04:00:00Z'},
  };
  await db.begin(tx => repairs.syncPublishedProject(ownerUser, tx, op, files, 'rev_dm'));
  assert.equal(state.pdfplans[0].cloud_workbook_version, 'wb_dm:2026-12-28T04:00:00Z');
  assert.deepEqual(state.pdfplans[0].cloud_base_state.drive_checksums, ['project_drive_meta', 'pdf_dm', 'a'.repeat(64), 'wb_dm', 'b'.repeat(64)]);
  assert.deepEqual(state.pdfplans[0].cloud_base_state.drive_pair, ['project_drive_meta', 'pdf_dm', '11', 'wb_dm', '22']);
  assert.equal(state.pdfplans[0].cloud_base_state.mobile_workbook.version, 'wb_dm:2026-12-28T04:00:00Z');
});

test('syncPublishedProject creates due alerts, purges removed non-repair defects, and deletes all button artifacts', async () => {
  const {state, db, repairs} = createHarness();
  const mkDue = '77777777-7777-4777-8777-777777777777';
  const repId = '88888888-8888-4888-8888-888888888888';
  const op1 = {
    entity: 'project_alerts',
    payload: {
      name: 'Planta Alertas', owner_username: 'company_owner', pages: [{width: 600, height: 800}], files: {source: {size: 100}},
      manifest: {
        format: 'motor-plan-project', version: 3, kind: 'pdf', name: 'Planta Alertas',
        owner_username: 'company_owner', sectors: [], display_settings: {},
        markers: [{
          page: 1, x: 0.3, y: 0.3, label: 'Bomba Alert', sheet: 'Bomba Alert',
          maintenance_key: mkDue,
          maintenance: {last_date: '2026-11-01', interval: 1, unit: 'months'},
          maintenance_responsibles: ['company_member_3'],
          maintenance_supervisors: ['company_owner'],
          maintenance_defects: [
            {key: 'Empaque', value: 'Reseco', urgency: 8, recipient: ''},
            {key: 'Eje', value: 'Torcido', urgency: 6, recipient: 'user:2', repair_id: repId},
          ],
        }],
      },
    },
  };
  await db.begin(tx => repairs.syncPublishedProject(ownerUser, tx, op1, {source: {id: 'pdf_al'}, workbook: {id: 'wb_al'}}, 'rev_1'));
  assert.ok(state.notifications.some(n => n.kind === 'alert' && n.maintenance_key === mkDue && n.recipient_id === 3));
  assert.ok(state.inboxStates.has('3'), 'Expected responsible inbox to be touched');
  assert.ok(state.notifications.some(n => n.kind === 'defect' && n.maintenance_key === mkDue && n.title === 'Empaque'));

  // Removing non-repair defect deletes its defect notification immediately.
  const op2 = structuredClone(op1);
  op2.payload.manifest.markers[0].maintenance_defects = [
    {key: 'Eje', value: 'Torcido', urgency: 6, recipient: 'user:2', repair_id: repId},
  ];
  await db.begin(tx => repairs.syncPublishedProject(ownerUser, tx, op2, {source: {id: 'pdf_al'}, workbook: {id: 'wb_al'}}, 'rev_2'));
  assert.equal(state.notifications.some(n => n.kind === 'defect' && n.maintenance_key === mkDue && n.title === 'Empaque'), false);

  // Add pending submission, legacy null-key defect, and latest maintenance, then delete the button.
  state.submissions = [{id: 501, maintenance_key: mkDue, status: 'pending', submitted_by_id: 3, button_name: 'Bomba Alert', drive_images: []}];
  state.latest.set(mkDue, {maintenance_key: mkDue, title: 'Prev', description: '', performed_on: '2026-11-01'});
  state.notifications.push(
    {id: 950, kind: 'review', maintenance_key: mkDue, recipient_id: 1, review_report_id: 501, button_deleted: false},
    {id: 951, kind: 'defect', maintenance_key: null, recipient_id: 1, plan_name: 'Planta Alertas', button_name: 'Bomba Alert', message: 'Urgencia 8,0/10 · Tapa · Bomba Alert', button_deleted: false},
  );
  const op3 = structuredClone(op2);
  op3.payload.manifest.markers = [];
  await db.begin(tx => repairs.syncPublishedProject(ownerUser, tx, op3, {source: {id: 'pdf_al'}, workbook: {id: 'wb_al'}}, 'rev_3'));
  assert.equal(state.notifications.some(n => n.maintenance_key === mkDue || n.id === 950 || n.id === 951), false);
  assert.equal(state.submissions.length, 0);
  assert.equal(state.repairs.length, 0);
  assert.ok(state.resolved.has(repId));
  assert.equal(state.latest.has(mkDue), false);
});

test('repairs.reserve cancels prior unfinished op by same user for retry and repairs.upload accepts relaxed JPEG', async () => {
  const {state, repairs} = createHarness();
  state.repairs.push({
    id: REPAIR_ID, maintenance_key: MAINT_KEY, plan_key: 'plan-1', plan_name: 'Planta',
    button_name: 'Bomba 1', piece: 'Sello', defect: 'Fuga',
    assigned_by_id: 1, assignee_id: 3, assigner_name: 'Owner Uno', assignee_name: 'Trabajador Tres',
    status: 'open', attempt: 0, performed_on: null, title: '', description: '',
    maintenance_title: '', maintenance_description: '', maintenance_result: '',
    repair_feedback: '', maintenance_feedback: '',
  });
  const op2 = '99999999-9999-4999-8999-999999999999';
  await repairs.reserve(workerUser, 3, REPAIR_ID, {
    operation_id: OP_ID, attempt: 0, title: 'Intento 1', description: 'Ok', performed_on: '2026-12-07',
    full_maintenance: false, photos: [{maintenance: false}],
  });
  // Retry with a new operation_id by the same worker must NOT throw 423.
  await repairs.reserve(workerUser, 3, REPAIR_ID, {
    operation_id: op2, attempt: 0, title: 'Intento 2', description: 'Ok 2', performed_on: '2026-12-07',
    full_maintenance: false, photos: [{maintenance: false}],
  });
  assert.equal(state.operations.get(OP_ID).state, 'conflict');
  assert.equal(state.operations.get(op2).state, 'reserved');
  // Upload with content-type charset, missing content-length, and no trailing FF D9 succeeds.
  const req = new Request('https://example.test/repair-upload', {
    method: 'PUT',
    headers: {'content-type': 'image/jpeg; charset=binary'},
    body: new Uint8Array([255, 216, 255, 224, 10, 20, 30]),
  });
  const res = await repairs.upload(workerUser, op2, 1, req);
  assert.equal(res.saved, true);
});
