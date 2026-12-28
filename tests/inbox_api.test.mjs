import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { webcrypto } from 'node:crypto';
import { createInbox } from '../supabase-api/functions/mobile-api/inbox.mjs';
import { createSpareParts } from '../supabase-api/functions/mobile-api/spare_parts.mjs';
import { createRepairs } from '../supabase-api/functions/mobile-api/repairs.mjs';

globalThis.crypto ??= webcrypto;
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

test('inbox.revision throttles pruneExpired/ensureOwnAlerts within 60s while reflecting state updates immediately', async () => {
  let stateRev = 'rev-1';
  let notifTotal = 0;
  let pendingSig = '';
  let deleteCalls = 0;
  let alertScanCalls = 0;
  const user = { company_id: 'comp-1', username: 'worker_1', role: 'worker', primary_administrator: false, first_name: 'Ana', last_name: 'Op' };
  const q = async (sql) => {
    const s = sql.replace(/\s+/g, ' ').trim();
    if (s.includes('information_schema.columns') && s.includes('created_at')) return [{ ok: 1 }];
    if (s.includes('information_schema.tables') && s.includes('defectrepair')) return [{ ok: 1 }];
    if (s.startsWith('SELECT n.id FROM "tenant_a"."mobileApp_maintenancenotification" n') && s.includes('LIMIT 1')) {
      deleteCalls += 1;
      return [{ id: 1 }];
    }
    if (s.startsWith('DELETE FROM')) {
      return [];
    }
    if (s.includes('SELECT DISTINCT ON (b.maintenance_key)')) {
      alertScanCalls += 1;
      return [];
    }
    if (s.includes('maintenanceinboxstate')) {
      return [{ day: '2026-12-23', revision: stateRev, total: notifTotal, latest_id: notifTotal ? '9' : '', latest_at: '', pending_sig: pendingSig }];
    }
    if (s.includes('FROM "tenant_a"."mobileApp_maintenancenotification" n')) {
      return [];
    }
    return [];
  };
  const inbox = createInbox({
    db: { begin: async cb => cb({ unsafe: q }) },
    q,
    table: (s, t) => `"${s}"."${t}"`,
    tenant: () => 'tenant_a',
    userId: async () => 7,
    drive: async () => new Response('{}', { status: 200 }),
    credentials: async () => ({}),
    requireValue: (cond, msg, status = 400) => {
      if (!cond) throw Object.assign(new Error(msg), { status });
    },
  });

  const first = await inbox.revision(user, 7);
  assert.equal(deleteCalls, 1);
  assert.equal(alertScanCalls, 1);
  assert.ok(first.endsWith(':rev-1'));

  stateRev = 'rev-2';
  const second = await inbox.revision(user, 7);
  assert.equal(deleteCalls, 1, 'Expected pruneExpired to be throttled within 60s on polling revision()');
  assert.equal(alertScanCalls, 1, 'Expected ensureOwnAlerts to be throttled within 60s on polling revision()');
  assert.ok(second.endsWith(':rev-2'), 'Expected revision token to immediately reflect state change');

  notifTotal = 3;
  pendingSig = '41,42';
  const third = await inbox.revision(user, 7);
  assert.notEqual(third, second, 'Expected revision token to reflect live notification and pending submission changes');
  assert.ok(third.endsWith(':rev-2'));
  assert.ok(third.includes(':3:9:') && third.includes(':41,42:'));

  const snap = await inbox.snapshot(user, 7);
  assert.equal(deleteCalls, 2, 'Expected snapshot() to force pruneExpired check');
  assert.equal(alertScanCalls, 2, 'Expected snapshot() to force ensureOwnAlerts check');
  assert.ok(snap.revision.endsWith(':rev-2'));
});

test('mobile-api index.ts deduplicates credentials/OAuth refreshes and parallelizes projectMetadata queries', () => {
  const indexSrc = fs.readFileSync(path.join(ROOT, 'supabase-api/functions/mobile-api/index.ts'), 'utf8');
  assert.match(indexSrc, /const credentialsInflight=new Map/);
  assert.match(indexSrc, /const driveTokenRefreshes=new Map/);
  assert.match(indexSrc, /driveTokenRefreshes\.delete\(user\.company_id\)/);
  const metaStart = indexSrc.indexOf('async function projectMetadata(');
  const metaSlice = indexSrc.slice(metaStart, indexSrc.indexOf('requireValue(rows.length===1', metaStart));
  assert.match(metaSlice, /await Promise\.all\(\[/);
});

test('all notification INSERTs include created_at and now() when column exists, and snapshot exposes is_responsible', async () => {
  const executedInserts = [];
  const MKEY = '11111111-1111-4111-8111-111111111111';
  const OP_ID = '22222222-2222-4222-8222-222222222222';
  const REPAIR_ID = '33333333-3333-4333-8333-333333333333';
  const userWorker = { company_id: 'comp-1', principal_id: 'p-11', username: 'worker_11', role: 'worker', primary_administrator: false, first_name: 'Vicente', last_name: 'Op' };
  const userAdmin = { company_id: 'comp-1', principal_id: 'p-1', username: 'admin_1', role: 'administrator', primary_administrator: true, first_name: 'Ana', last_name: 'Jefa' };
  const members = [
    { id: 1, username: 'admin_1', first_name: 'Ana', last_name: 'Jefa', role: 'administrator', primary: true, primary_administrator: true },
    { id: 11, username: 'worker_11', first_name: 'Vicente', last_name: 'Op', role: 'worker', primary: false, primary_administrator: false },
  ];
  const buttonRow = {
    id: 50, plan_pk: 9, kind: 'pdf', marker: 'pdfmarker', maintenance_key: MKEY,
    last_day: '2026-11-23', due_day: '2026-12-23', maintenance_interval: 1, maintenance_unit: 'months',
    plan_name: 'Plano.pdf', label: 'Jthttg54', category_id: null, category_name: '',
    button_creator: 'admin_1', maintenance_responsibles: ['worker_11'], maintenance_supervisors: ['admin_1'],
    imported_by_id: 1, owner_username: 'admin_1',
  };
  let noticeRows = [
    {
      id: 688, kind: 'alert', recipient_id: 11, responsible_id: 11, responsible_name: 'Vicente Op',
      maintenance_key: MKEY, last_maintenance: '2026-11-23', due_date: '2026-12-23', day: '2026-12-23',
      plan_name: 'Plano.pdf', button_name: 'Jthttg54', category_name: '', button_deleted: false,
    },
  ];
  let reportRow = {
    id: 42, maintenance_key: MKEY, submitted_by_id: 11, status: 'uploading',
    last_day: '2026-11-23', due_day: '2026-12-23', last_maintenance: '2026-11-23', due_date: '2026-12-23',
    performed: '2026-12-23', plan_name: 'Plano.pdf', button_name: 'Jthttg54', responsible_name: 'Vicente Op',
    title: 'listo', description: 'si', drive_images: [],
  };
  let repairRow = {
    id: REPAIR_ID, maintenance_key: MKEY, plan_key: 'plan_1', plan_name: 'Plano.pdf', button_name: 'Jthttg54',
    piece: 'Pieza', defect: 'Falla', assigned_by_id: 1, assignee_id: 11, assigner_name: 'Ana Jefa',
    assignee_name: 'Vicente Op', status: 'open', attempt: 0, performed_on: '2026-12-23', performed_day: '2026-12-23',
    title: 'Arreglado', description: 'Ok', maintenance_title: '', maintenance_description: '',
    maintenance_result: '', repair_feedback: '', maintenance_feedback: '',
  };
  const q = async (sql, args = []) => {
    const s = sql.replace(/\s+/g, ' ').trim();
    if (s.includes('information_schema.columns') && s.includes("column_name='created_at'")) return [{ ok: 1 }];
    if (s.includes('information_schema.columns') && s.includes("column_name='used_parts'")) return [{ ok: 1 }];
    if (s.includes('information_schema.tables')) return [{ ok: 1 }];
    if (s.startsWith('INSERT INTO') && s.includes('mobileApp_maintenancenotification')) {
      executedInserts.push(s);
      return [{ id: 999 }];
    }
    if (s.includes('maintenanceinboxstate')) return [{ day: '2026-12-23', revision: 'r1' }];
    if (s.includes('FROM "tenant_a"."mobileApp_maintenancenotification" n') && s.includes('ORDER BY n.day DESC')) return noticeRows;
    if (s.includes('SELECT DISTINCT ON (b.maintenance_key)')) return [];
    if (s.includes('FROM "tenant_a"."mobileApp_pdfmarker" b JOIN')) return [buttonRow];
    if (s.includes('FROM "tenant_a"."auth_user" u LEFT JOIN')) return members;
    if (s.includes('FROM "tenant_a"."auth_user" WHERE id=$1')) return [{ ok: 1 }];
    if (s.includes('FROM "tenant_a"."mobileApp_planrole"')) return [];
    if (s.includes('FROM "tenant_a"."mobileApp_maintenancesubmission" WHERE id=$1')) return [reportRow];
    if (s.includes('FROM "tenant_a"."mobileApp_maintenancenotification" WHERE id=$1')) return [noticeRows[0]];
    if (s.includes('FROM app_mobile.report_requests')) return [{ operation_id: OP_ID, report_id: 42, confirmed: false }];
    if (s.includes('FROM app_mobile.operations')) return [{ id: OP_ID, kind: 'repair_report', state: 'reserved', payload: { repair_id: REPAIR_ID, attempt: 0, title: 'Fix', description: 'Ok', performed_on: '2026-12-23', full_maintenance: false, photos: [] } }];
    if (s.includes('FROM "tenant_a"."mobileApp_defectrepair"')) return [repairRow];
    if (s.includes('SELECT to_char(') && s.includes('AS today')) return [{ today: '2026-12-23' }];
    if (s.includes('AS due')) return [{ due: '2027-01-23' }];
    if (s.startsWith('UPDATE') && s.includes("kind='confirmed'")) return [];
    if (s.startsWith('UPDATE') && s.includes('SET low_stock_alert_active')) return [];
    if (s.startsWith('UPDATE') && s.includes('SET stock=$2')) return [];
    if (s.includes('FROM "tenant_a"."mobileApp_sparepart" s')) return [{ id: 5, name: 'Filtro', is_mandatory: true, stock: 1, min_stock: 2, alert_enabled: true, low_stock_alert_active: false, category_id: null, category_name: '' }];
    if (s.includes('FROM "tenant_a"."auth_user" u LEFT JOIN') === false && s.includes("='administrator'")) return [{ id: 1 }];
    return [];
  };
  const db = { begin: async cb => cb({ unsafe: q }), json: v => v };
  const requireValue = (cond, msg, status = 400) => {
    if (!cond) throw Object.assign(new Error(msg), { status });
  };
  let inbox;
  const spareParts = createSpareParts({
    db, q, table: (s, t) => `"${s}"."${t}"`, tenant: () => 'tenant_a', requireValue,
    inbox: { touch: (...a) => inbox.touch(...a), hasCreatedAtColumn: (...a) => inbox.hasCreatedAtColumn(...a) },
  });
  inbox = createInbox({
    db, q, table: (s, t) => `"${s}"."${t}"`, tenant: () => 'tenant_a', userId: async () => 11,
    drive: async () => new Response('{}', { status: 200 }), credentials: async () => ({}), requireValue, spareParts,
  });
  const repairs = createRepairs({
    db, q, table: (s, t) => `"${s}"."${t}"`, tenant: () => 'tenant_a',
    drive: async () => new Response('{}', { status: 200 }), credentials: async () => ({}),
    requireValue, PublicError: class extends Error {}, inbox,
    directory: async () => members, recipientKeyFor: (_c, m) => String(m.id), spareParts,
  });

  // is_responsible exposed per viewer uid
  const workerSnap = await inbox.snapshot(userWorker, 11);
  assert.equal(workerSnap.items[0].is_responsible, true);
  const adminSnap = await inbox.snapshot(userAdmin, 1);
  assert.equal(adminSnap.items[0].is_responsible, false);

  // Trigger inbox inserts: confirm('review'), decide('accept'), decide('reject'), reply, announce
  await inbox.confirm(userWorker, 11, OP_ID);
  reportRow.status = 'pending';
  await inbox.decide(userAdmin, 1, 42, 'accept');
  await inbox.decide(userAdmin, 1, 42, 'reject');
  noticeRows[0].recipient_id = 1;
  await inbox.reply(userAdmin, 1, 688, 'Revisar');
  await inbox.announce(userAdmin, { title: 'Aviso', message: 'Hola', all_users: true }, members);

  // Trigger spare_parts low_stock insert
  await spareParts.applyUsage(userWorker, 11, [{ spare_part_id: 5, quantity: 1 }], { submissionId: 42, maintenanceKey: MKEY }, null);

  // Trigger repairs confirm('inspect') & review('general') & decline('general')
  await repairs.confirm(userWorker, 11, OP_ID);
  repairRow.status = 'review';
  repairRow.assigned_by_id = 1;
  await repairs.review(userAdmin, 1, REPAIR_ID, { attempt: 0, repair_decision: 'accept' });
  repairRow.status = 'open';
  repairRow.assigned_by_id = 99;
  await repairs.decline(userAdmin, 11, REPAIR_ID);

  assert.ok(executedInserts.length >= 8, `Expected >= 8 notification inserts, got ${executedInserts.length}`);
  for (const sql of executedInserts) {
    assert.match(sql, /created_at/, `Missing created_at column in INSERT: ${sql}`);
    assert.match(sql, /now\(\)/, `Missing now() value in INSERT: ${sql}`);
  }
});

test('primary admin (company_owner) receives pending submissions without review notice row and gets confirmed updates', async () => {
  const MKEY = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
  const owner = { company_id: 'comp-2', principal_id: 'owner:comp-2', username: 'company_owner', role: 'administrator', primary_administrator: true, first_name: 'Luis', last_name: 'Owner' };
  const members = [
    // Simulate a tenant row where is_primary_administrator was accidentally false on company_owner!
    { id: 1, username: 'company_owner', first_name: 'Luis', last_name: 'Owner', role: 'administrator', primary: false, primary_administrator: false },
    { id: 2, username: 'company_member_2', first_name: 'Vicente', last_name: 'Tech', role: 'worker', primary: false, primary_administrator: false },
  ];
  const buttonRow = {
    id: 77, plan_pk: 5, kind: 'pdf', marker: 'pdfmarker', maintenance_key: MKEY,
    last_day: '2026-11-28', due_day: '2026-12-28', maintenance_interval: 1, maintenance_unit: 'months',
    plan_name: 'Motores.pdf', label: 'M1', category_id: null, category_name: '',
    button_creator: 'company_member_2', maintenance_responsibles: ['company_member_2', 'company_owner'],
    maintenance_supervisors: ['company_member_2'], imported_by_id: 2, owner_username: 'company_member_2',
  };
  let ensuredCalled = 0;
  let confirmedUpdateSql = '';
  let confirmedUpdateArgs = null;
  const touched = [];
  const q = async (sql, args = []) => {
    const s = sql.replace(/\s+/g, ' ').trim();
    if (s.includes('information_schema.columns') && s.includes("column_name='created_at'")) return [{ ok: 1 }];
    if (s.includes('information_schema.tables')) return [{ ok: 1 }];
    if (s.includes('maintenanceinboxstate') && s.startsWith('SELECT')) {
      return [{ day: '2026-12-28', revision: 'rev-o1', total: 1, latest_id: '501', latest_at: '2026-12-28T10:00:00Z', pending_sig: '88' }];
    }
    if (s.startsWith('INSERT INTO') && s.includes('maintenanceinboxstate')) {
      touched.push(args[0]);
      return [];
    }
    if (s.includes('FROM "tenant_b"."mobileApp_maintenancenotification" n') && s.includes('ORDER BY n.day DESC')) {
      return [{
        id: 501, pk: 501, kind: 'confirmed', recipient_id: 1, responsible_id: 2, responsible_name: 'Vicente Tech',
        maintenance_key: MKEY, last_maintenance: '2026-12-28', due_date: '2027-01-28', day: '2026-12-28',
        plan_name: 'Motores.pdf', button_name: 'M1', category_name: '', button_deleted: false,
        latest_title: 'Cambio sello', latest_description: 'OK', latest_date: '2026-12-28', latest_used_parts: [],
        created_at_key: '20261228103000123456',
      }];
    }
    if (s.includes('FROM "tenant_b"."mobileApp_maintenancesubmission"') && s.includes("WHERE status='pending'")) {
      return [{
        pk: 88, maintenance_key: MKEY, title: 'Lista mantención', description: 'Listo',
        plan_name: 'Motores.pdf', button_name: 'M1', responsible_name: 'Vicente Tech',
        created_at: '2026-12-28T12:00:00Z', last_day: '2026-11-28', due_day: '2026-12-28', photos: 1,
      }];
    }
    if (s.includes('FROM "tenant_b"."mobileApp_maintenancesubmission" WHERE id=$1')) {
      return [{
        id: 88, maintenance_key: MKEY, submitted_by_id: 2, status: 'pending',
        last_day: '2026-11-28', due_day: '2026-12-28', last_maintenance: '2026-11-28', due_date: '2026-12-28',
        performed: '2026-12-28', plan_name: 'Motores.pdf', button_name: 'M1', responsible_name: 'Vicente Tech',
        title: 'Segundo informe', description: 'Todo ok', drive_images: [],
      }];
    }
    if (s.includes('SELECT recipient_id FROM') && s.includes('review_report_id=$1')) {
      return [{ recipient_id: 99 }];
    }
    if (s.includes('FROM "tenant_b"."mobileApp_pdfmarker" b JOIN')) return [buttonRow];
    if (s.includes('FROM "tenant_b"."auth_user" u LEFT JOIN')) return members;
    if (s.includes('FROM "tenant_b"."mobileApp_planrole"')) return [];
    if (s.includes('AS due')) return [{ due: '2027-01-28' }];
    if (s.startsWith('UPDATE') && s.includes("kind='confirmed'")) {
      confirmedUpdateSql = s;
      confirmedUpdateArgs = args;
      return [{ id: 501 }];
    }
    return [];
  };
  const inbox = createInbox({
    db: { begin: async cb => cb({ unsafe: q }), json: v => v },
    q,
    table: (s, t) => `"${s}"."${t}"`,
    tenant: () => 'tenant_b',
    userId: async () => 1,
    drive: async () => new Response('{}', { status: 200 }),
    credentials: async () => ({}),
    requireValue: (cond, msg, status = 400) => {
      if (!cond) throw Object.assign(new Error(msg), { status });
    },
    ensureCompanyOwner: async () => { ensuredCalled += 1; return 1; },
  });

  const snap = await inbox.snapshot(owner, 1);
  assert.ok(ensuredCalled >= 1, 'Expected ensureCompanyOwner to be invoked');
  assert.equal(snap.reviews.length, 1, 'Pending submission must appear even without kind=review notice');
  assert.equal(snap.reviews[0].pk, 88);
  assert.equal(snap.events.length, 2);
  assert.equal(snap.events[0].kind, 'confirmed');
  assert.ok(snap.events[0].id.endsWith(':20261228103000123456'), 'Expected confirmed event id to include created_at_key');
  assert.equal(snap.events[1].kind, 'review');
  assert.equal(snap.events[1].report_pk, 88);

  const roles = await inbox.roles(owner, buttonRow, null, members);
  assert.equal(roles.supervisors.length, 1);
  assert.equal(roles.supervisors[0].id, 1, 'company_owner must be recognized as primary supervisor');
  assert.equal(roles.responsible.some(m => m.id === 1), false, 'company_owner must be excluded from responsible');

  await inbox.decide(owner, 1, 88, 'accept');
  assert.match(confirmedUpdateSql, /title=\$10,description=\$11/);
  assert.equal(confirmedUpdateArgs[9], 'Segundo informe');
  assert.equal(confirmedUpdateArgs[10], 'Todo ok');
  assert.ok(touched.includes('1') && touched.includes('2') && touched.includes('99'), 'Expected primary admin, worker, and previous reviewer to be touched');
});

test('index.ts wires ensureCompanyOwner, ensureWorkspaceUser, and publications liveState', () => {
  const indexSrc = fs.readFileSync(path.join(ROOT, 'supabase-api/functions/mobile-api/index.ts'), 'utf8');
  assert.match(indexSrc, /async function ensureCompanyOwner\(/);
  assert.match(indexSrc, /async function ensureWorkspaceUser\(/);
  assert.match(indexSrc, /createInbox\(\{[^}]*ensureCompanyOwner/);
  assert.match(indexSrc, /createPublications\(\{[^}]*liveState/);
});

test('inbox snapshot guards jsonb_array_length against non-array legacy drive_images', () => {
  const inboxSrc = fs.readFileSync(path.join(ROOT, 'supabase-api/functions/mobile-api/inbox.mjs'), 'utf8');
  assert.doesNotMatch(inboxSrc, /,\s*jsonb_array_length\(drive_images\)/);
  assert.match(inboxSrc, /CASE WHEN jsonb_typeof\(drive_images\) = 'array' THEN jsonb_array_length\(drive_images\) ELSE 0 END AS photos/);
  assert.doesNotMatch(inboxSrc, /JSON\.stringify\(ids\)/);
});
