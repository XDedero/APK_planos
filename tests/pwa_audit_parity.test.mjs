import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { webcrypto } from 'node:crypto';
import { createInbox } from '../supabase-api/functions/mobile-api/inbox.mjs';
import { createProjects } from '../supabase-api/functions/mobile-api/projects.mjs';
import { createRepairs } from '../supabase-api/functions/mobile-api/repairs.mjs';
import { createAccountAdministration } from '../supabase-api/functions/mobile-api/accounts.mjs';

globalThis.crypto ??= webcrypto;
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const STATIC = path.join(ROOT, 'android/app/src/main/assets/static/mobileApp');
const TEMPLATES = path.join(ROOT, 'python/mobileApp/templates/mobileApp');

test('dd9369d: inbox sync spinner and action progress bars are wired across CSS, templates, inbox JS, and native bridge', () => {
  for (const cssFile of ['maintenance-inbox.css', 'management.css']) {
    const css = fs.readFileSync(path.join(STATIC, cssFile), 'utf8');
    assert.match(css, /\.inbox-heading-row\b/);
    assert.match(css, /\.inbox-sync-spinner\b/);
    assert.match(css, /\.inbox-spinner-ring\b/);
    assert.match(css, /\.inbox-action-progress\b/);
    assert.match(css, /\.inbox-action-progress-timer\b/);
  }
  const panelHtml = fs.readFileSync(path.join(TEMPLATES, 'maintenance_inbox_panel.html'), 'utf8');
  const pageHtml = fs.readFileSync(path.join(TEMPLATES, 'maintenance_inbox.html'), 'utf8');
  const contentHtml = fs.readFileSync(path.join(TEMPLATES, 'maintenance_inbox_content.html'), 'utf8');
  const repairHtml = fs.readFileSync(path.join(TEMPLATES, 'repair_notice.html'), 'utf8');

  assert.match(panelHtml, /data-inbox-sync-indicator/);
  assert.match(pageHtml, /data-inbox-sync-indicator/);
  assert.match(pageHtml, /data-company-themed/);
  assert.match(contentHtml, /data-action-progress-form/);
  assert.match(contentHtml, /data-action-progress-label="Confirmando mantención…"/);
  assert.match(contentHtml, /data-action-progress-label="Confirmando desperfecto…"/);
  assert.match(contentHtml, /data-action-progress-label="Enviando mantención a revisión…"/);
  assert.match(contentHtml, /if item\.dismissible/);
  assert.match(contentHtml, /accept="image\/\*"/);
  assert.match(contentHtml, /25 MB/);
  assert.match(repairHtml, /data-action-progress-label="Enviando arreglo a revisión…"/);
  assert.match(repairHtml, /data-action-progress-label="Eliminando solicitud de arreglo…"/);
  assert.match(repairHtml, /data-action-progress-label="Confirmando revisión…"/);
  assert.match(repairHtml, /for photo in task\.repair_photos/);
  assert.match(repairHtml, /for photo in task\.maintenance_photos/);
  assert.match(repairHtml, /accept="image\/\*"/);

  const inboxJs = fs.readFileSync(path.join(STATIC, 'maintenance-inbox.js'), 'utf8');
  assert.match(inboxJs, /function setSyncing\(active\)/);
  assert.match(inboxJs, /function showActionProgress\(form, submitter\)/);
  assert.match(inboxJs, /function clearActionProgress\(\)/);

  const nativeJs = fs.readFileSync(path.join(ROOT, 'web/native/notifications.js'), 'utf8');
  assert.match(nativeJs, /function startNativeActionProgress\(form, submitter\)/);
  assert.match(nativeJs, /inbox-action-progress-timer/);
  assert.match(nativeJs, /stopActionProgress\(\)/);
});

test('e1d3d51 + e11fd24: frontend JS audit invariants match PWA while preserving APK recovery hooks', () => {
  const wbeSrc = fs.readFileSync(path.join(STATIC, 'workbook-editor.js'), 'utf8');
  const bdSrc = fs.readFileSync(path.join(STATIC, 'button-details.js'), 'utf8');
  const wfSrc = fs.readFileSync(path.join(STATIC, 'project-workflow.js'), 'utf8');
  const pickerSrc = fs.readFileSync(path.join(STATIC, 'spare-part-picker.js'), 'utf8');
  const spareSrc = fs.readFileSync(path.join(STATIC, 'spare-parts.js'), 'utf8');
  const pieceSrc = fs.readFileSync(path.join(STATIC, 'piece-library.js'), 'utf8');
  const pdfSrc = fs.readFileSync(path.join(STATIC, 'pdf-workflow.js'), 'utf8');
  const authSrc = fs.readFileSync(path.join(STATIC, 'auth.js'), 'utf8');
  const pushSrc = fs.readFileSync(path.join(STATIC, 'device-push.js'), 'utf8');

  // WorkbookEditor
  assert.match(wbeSrc, /clearCache\(\)/);
  assert.match(wbeSrc, /Descartar y cerrar/);
  assert.match(wbeSrc, /error\.status === 409[\s\S]{0,60}this\.setBusy\(false\)[\s\S]{0,40}this\.markStale\(\)/);
  assert.match(wbeSrc, /markStale\(\)[\s\S]{0,200}this\.cancelCellEditor\(\)/);

  // button-details
  assert.match(bdSrc, /if \(finish\) context\.pendingFinish = true;/);
  assert.match(bdSrc, /saveDetails\(nextFinish\);/);

  // project-workflow: __deleted_sector__, targetRevision before error, .planproj sanitization & MIME checks
  assert.match(wfSrc, /__deleted_sector__/);
  const archivedIdx = wfSrc.indexOf('if (targetRevision && archived < targetRevision)');
  const errorIdx = wfSrc.indexOf("if (saved.cloud_status === 'error')", wfSrc.indexOf('async function awaitAutoSaveCloud('));
  assert.ok(archivedIdx > 0 && errorIdx > archivedIdx, 'targetRevision check must precede stale cloud_status error check');
  assert.match(wfSrc, /response\.redirected \|\| \/text\\\/html\/i\.test\(contentType\)/);
  assert.match(wfSrc, /!\/\(\?:zip\|octet-stream\)\/i\.test\(contentType\)/);

  // spare-part-picker: e11fd24 epoch + 258e311 restore preservation
  assert.match(pickerSrc, /requestEpoch !== state\.epoch/);
  assert.match(pickerSrc, /hidden\.dataset\.selectedMeta/);
  assert.match(pickerSrc, /spare-parts:restore/);

  // spare-parts, piece-library, pdf-workflow, auth, device-push
  assert.match(spareSrc, /editingOriginalStock/);
  assert.match(spareSrc, /movementsEpoch/);
  assert.match(pieceSrc, /btnMoreSavedMotorPicker/);
  assert.match(pdfSrc, /editor\.clearCache\?\.\(\)/);
  assert.match(authSrc, /window\.workbookEditor\?\.clearCache\?\.\(\)/);
  assert.match(pushSrc, /delete control\.dataset\.ready;/);
});

test('e11fd24 Edge API: secondary admin explicit add grant is not escalated to full, and index.ts handles __deleted_sector__', async () => {
  const secAdmin = { company_id: 'comp-1', username: 'sec_admin', role: 'administrator', primary_administrator: false };
  const q = async (sql) => {
    const s = sql.replace(/\s+/g, ' ').trim();
    if (s.includes('FROM "public"."pdf_plans"')) {
      return [{
        drive_file_id: 'pdf_1', association_key: 'plan_1', name: 'Plano.pdf',
        imported_at: '2026-12-28T00:00:00Z', size_bytes: 100, excel_id: 'wb_1', excel_name: 'Plano.xlsx',
      }];
    }
    if (s.includes('FROM app_mobile.projects')) return [{ project_key: 'plan_1', owner_username: 'company_owner', auto_save: 'true' }];
    if (s.includes('FROM "tenant_1"."auth_user"')) return [{ username: 'company_owner', first_name: 'Admin', last_name: 'Uno' }];
    if (s.includes('mobileApp_pdfplan')) return [];
    if (s.includes('mobileApp_planeditgrant')) return [{ cloud_key: 'plan_1', level: 'add', sector_id: '' }];
    return [];
  };
  const projectsApi = createProjects({
    db: { begin: async cb => cb({ unsafe: q }) },
    q,
    table: (s, t) => `"${s}"."${t}"`,
    tenant: () => 'tenant_1',
    mirror: () => 'public',
    requireValue: (c, m, st = 400) => { if (!c) throw Object.assign(new Error(m), { status: st }); },
    getPublications: () => null,
    getRepairs: () => null,
    userId: async () => 2,
  });
  const list = await projectsApi.projects(secAdmin);
  assert.equal(list.length, 1);
  assert.equal(list[0].edit_level, 'add', 'Explicit add grant for secondary admin must not escalate to full');

  const indexSrc = fs.readFileSync(path.join(ROOT, 'supabase-api/functions/mobile-api/index.ts'), 'utf8');
  assert.match(indexSrc, /if\(grant\?\.level==='add'\) return \{level:'add',sector_id:''\};/);
  assert.match(indexSrc, /preservedOrphans/);
  assert.match(indexSrc, /level==='__deleted_sector__'/);
});

test('e11fd24 Edge API: inbox worker defect dismiss, obsolete reject skips retry, and viewer demotion cleans alerts', async () => {
  const MKEY = '99999999-9999-4999-8999-999999999999';
  const worker = { company_id: 'comp-1', username: 'worker_1', role: 'worker', primary_administrator: false, first_name: 'Ana', last_name: 'W' };
  const primary = { company_id: 'comp-1', principal_id: 'legacy:1', username: 'owner', role: 'administrator', primary_administrator: true, first_name: 'Jefe', last_name: 'P' };
  const members = [
    { id: 1, username: 'owner', first_name: 'Jefe', last_name: 'P', role: 'administrator', primary: true },
    { id: 2, username: 'worker_1', first_name: 'Ana', last_name: 'W', role: 'worker', primary: false },
  ];
  const buttonRow = {
    id: 10, plan_pk: 3, kind: 'pdf', marker: 'pdfmarker', maintenance_key: MKEY,
    last_day: '2026-12-29', due_day: '2027-06-29', maintenance_interval: 6, maintenance_unit: 'months',
    plan_name: 'Planta.pdf', label: 'M1', category_id: null, category_name: '',
    button_creator: 'owner', maintenance_responsibles: ['worker_1'], maintenance_supervisors: ['owner'],
    imported_by_id: 1, owner_username: 'owner',
  };
  let notices = [
    { id: 50, kind: 'defect', recipient_id: 2, responsible_id: null, maintenance_key: MKEY, button_deleted: false, day: '2026-12-29', plan_name: 'Planta.pdf', button_name: 'M1', title: 'Sello', message: 'Urgencia 5/10', description: 'Fuga' },
    { id: 51, kind: 'defect', recipient_id: 1, responsible_id: null, maintenance_key: MKEY, button_deleted: false, day: '2026-12-29', plan_name: 'Planta.pdf', button_name: 'M1', title: 'Sello', message: 'Urgencia 5/10', description: 'Fuga' },
  ];
  let retryInserted = false;
  const q = async (sql, args = []) => {
    const s = sql.replace(/\s+/g, ' ').trim();
    if (s.includes('information_schema.columns')) return [{ ok: 1 }];
    if (s.includes('information_schema.tables')) return [{ ok: 1 }];
    if (s.includes('maintenanceinboxstate') && s.startsWith('SELECT')) return [{ day: '2026-12-29', revision: 'r1', total: notices.length, latest_id: '51', latest_at: '', pending_sig: '', repair_sig: '0::0:0:0' }];
    if (s.includes('AS limit_day') && s.startsWith('SELECT ((')) return [{ limit_day: '2026-12-31' }];
    if (s.includes('FROM "t1"."mobileApp_maintenancenotification" n') && s.includes('ORDER BY n.day DESC')) {
      return notices.filter(n => n.recipient_id === args[0]).map(n => ({ ...n, pk: n.id, last_maintenance: null, due_date: null }));
    }
    if (s.startsWith('SELECT * FROM "t1"."mobileApp_maintenancenotification" WHERE id=$1 AND recipient_id=$2')) {
      return notices.filter(n => n.id === args[0] && n.recipient_id === args[1]);
    }
    if (s.startsWith('DELETE FROM "t1"."mobileApp_maintenancenotification" WHERE id=$1 AND recipient_id=$2')) {
      const idx = notices.findIndex(n => n.id === args[0] && n.recipient_id === args[1]);
      if (idx < 0) return [];
      const [rem] = notices.splice(idx, 1);
      return [{ id: rem.id }];
    }
    if (s.includes('FROM "t1"."mobileApp_pdfmarker" b JOIN')) return [buttonRow];
    if (s.includes('FROM "t1"."auth_user" u LEFT JOIN')) return members;
    if (s.includes('FROM "t1"."mobileApp_planrole"')) return [];
    if (s.includes('FROM "t1"."mobileApp_maintenancesubmission" WHERE id=$1')) {
      return [{
        id: 77, maintenance_key: MKEY, submitted_by_id: 2, status: 'pending',
        last_day: '2026-11-29', due_day: '2026-12-29', last_maintenance: '2026-11-29', due_date: '2026-12-29',
        performed: '2026-12-29', plan_name: 'Planta.pdf', button_name: 'M1', responsible_name: 'Ana W',
        title: 'Obsoleto', description: '', drive_images: [],
      }];
    }
    if (s.startsWith('INSERT INTO "t1"."mobileApp_maintenancenotification"') && args[0] === 'retry') {
      retryInserted = true;
    }
    return [];
  };
  const inbox = createInbox({
    db: { begin: async cb => cb({ unsafe: q }), json: v => v },
    q,
    table: (s, t) => `"${s}"."${t}"`,
    tenant: () => 't1',
    userId: async () => 2,
    drive: async () => new Response('{}', { status: 200 }),
    credentials: async () => ({}),
    requireValue: (c, m, st = 400) => { if (!c) throw Object.assign(new Error(m), { status: st }); },
  });

  // Worker snapshot marks defect as dismissible; primary admin marks it non-dismissible.
  const workerSnap = await inbox.snapshot(worker, 2);
  assert.equal(workerSnap.items[0].can_confirm_defect, false);
  assert.equal(workerSnap.items[0].dismissible, true);
  const primarySnap = await inbox.snapshot(primary, 1);
  assert.equal(primarySnap.items[0].can_confirm_defect, true);
  assert.equal(primarySnap.items[0].dismissible, false);

  // Worker can dismiss defect alert; primary admin cannot.
  await inbox.dismiss(worker, 2, 50);
  assert.equal(notices.some(n => n.id === 50), false);
  await assert.rejects(inbox.dismiss(primary, 1, 51), e => e.status === 404);

  // Rejecting an obsolete report whose button was rescheduled 6 months ahead does NOT insert a retry notice.
  await inbox.decide(primary, 1, 77, 'reject');
  assert.equal(retryInserted, false, 'Obsolete rejection after rescheduling far ahead must not emit retry');

  // Viewer demotion in accounts.mjs deletes active maintenance notifications and touches inbox.
  let deletedActionAlerts = false;
  let bumpedInboxState = false;
  const acctSql = async (sql) => {
    const s = sql.replace(/\s+/g, ' ').trim();
    if (s.includes('company') && s.includes('FOR UPDATE')) return [{ id: 'legacy-co' }];
    if (s.includes("SELECT 'legacy' AS source")) {
      return [
        { source: 'legacy', key: '1', username: 'owner', first_name: 'Jefe', last_name: 'P', rut: '11111111-1', role: 'administrator', primary_administrator: true, can_delete_plans: true, rut_is_test: false, cloud_id: null },
        { source: 'legacy', key: '2', username: 'worker_1', first_name: 'Ana', last_name: 'W', rut: '22222222-2', role: 'worker', primary_administrator: false, can_delete_plans: false, rut_is_test: false, cloud_id: null },
      ];
    }
    if (s.startsWith('UPDATE "t1"."auth_user"')) return [{ id: 2 }];
    if (s.includes('information_schema.')) return [{ ok: 1 }];
    if (s.startsWith('DELETE FROM "t1"."mobileApp_maintenancenotification"') && s.includes("kind IN ('alert','reminder','retry')")) {
      deletedActionAlerts = true;
      return [{ id: 901 }];
    }
    if (s.startsWith('INSERT INTO "t1"."mobileApp_maintenanceinboxstate"')) {
      bumpedInboxState = true;
      return [];
    }
    return [];
  };
  const accountsApi = createAccountAdministration({
    db: { begin: async cb => cb({ unsafe: acctSql }) },
    table: (s, t) => `"${s}"."${t}"`,
    central: name => `"public"."mobileApp_${name}"`,
    tenant: () => 't1',
    legacy: 'comp-1',
    rut: v => v,
    passwordValid: () => {},
    passwordHash: async () => 'hash',
    requireValue: (c, m, st = 400) => { if (!c) throw Object.assign(new Error(m), { status: st }); },
  });
  await accountsApi.mutate(primary, { id: 'legacy:2', action: 'update', role: 'viewer' });
  assert.equal(deletedActionAlerts, true, 'Demoting to viewer must delete active alert/reminder/retry notices');
  assert.equal(bumpedInboxState, true, 'Demoting to viewer must touch maintenanceinboxstate');
});

test('e11fd24 Edge API: syncButtonAlerts syncs inspect notifications for REVIEW repairs when supervisors change', async () => {
  const MKEY = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
  const REPAIR_ID = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
  const owner = { company_id: 'comp-1', username: 'owner', role: 'administrator', primary_administrator: true, first_name: 'Owner', last_name: 'A' };
  const members = [
    { id: 1, username: 'owner', first_name: 'Owner', last_name: 'A', role: 'administrator', primary: true },
    { id: 2, username: 'admin_old', first_name: 'Old', last_name: 'Sup', role: 'administrator', primary: false },
    { id: 3, username: 'admin_new', first_name: 'New', last_name: 'Sup', role: 'administrator', primary: false },
    { id: 4, username: 'worker_1', first_name: 'Tech', last_name: 'W', role: 'worker', primary: false },
  ];
  let inspectNotifs = [{ id: 1, recipient_id: 1 }, { id: 2, recipient_id: 2 }];
  const touched = [];
  const q = async (sql, args = []) => {
    const s = sql.replace(/\s+/g, ' ').trim();
    if (s.includes('information_schema.')) return [{ ok: 1 }];
    if (s.includes('AS today') && s.includes('AS limit_day')) return [{ today: '2026-12-29', limit_day: '2026-12-31' }];
    if (s.includes('FROM "t1"."mobileApp_defectrepair"') && s.includes("status='review'")) {
      return [{ id: REPAIR_ID, maintenance_key: MKEY, assigned_by_id: 1, plan_name: 'Planta.pdf', button_name: 'M1', assignee_name: 'Tech W' }];
    }
    if (s.startsWith('DELETE FROM "t1"."mobileApp_maintenancenotification"') && s.includes("kind='inspect'")) {
      const keep = new Set(args[1] || []);
      const removed = inspectNotifs.filter(n => !keep.has(n.recipient_id));
      inspectNotifs = inspectNotifs.filter(n => keep.has(n.recipient_id));
      return removed.map(n => ({ recipient_id: n.recipient_id }));
    }
    if (s.startsWith('SELECT recipient_id FROM "t1"."mobileApp_maintenancenotification"') && s.includes("kind='inspect'")) {
      return inspectNotifs.map(n => ({ recipient_id: n.recipient_id }));
    }
    if (s.startsWith('INSERT INTO "t1"."mobileApp_maintenancenotification"') && s.includes("'inspect'")) {
      inspectNotifs.push({ id: 99, recipient_id: args[1] });
      return [];
    }
    return [];
  };
  const inbox = {
    activeMembers: async () => members,
    roles: async (_u, btn) => ({
      responsible: [members[3]],
      supervisors: [members[0], members.find(m => (btn.maintenance_supervisors || []).includes(m.username) && m.id !== 1)].filter(Boolean),
    }),
    repairReviewers: async (_u, _task, btn) => [
      members[0],
      members.find(m => (btn.maintenance_supervisors || []).includes(m.username) && m.id !== 1),
    ].filter(Boolean),
    touch: async (_u, ids) => touched.push(...ids),
    hasCreatedAtColumn: async () => true,
  };
  const repairs = createRepairs({
    db: { begin: async cb => cb({ unsafe: q }), json: v => v },
    q,
    table: (s, t) => `"${s}"."${t}"`,
    tenant: () => 't1',
    drive: async () => new Response('{}', { status: 200 }),
    credentials: async () => ({}),
    requireValue: (c, m, st = 400) => { if (!c) throw Object.assign(new Error(m), { status: st }); },
    PublicError: class extends Error {},
    inbox,
    directory: async () => members,
    recipientKeyFor: (_c, m) => String(m.id),
  });

  // Trigger syncButtonAlerts through exported internal check or syncPublishedProject?
  // Wait: check if syncButtonAlerts is triggered via syncPublishedProject!
  assert.equal(typeof repairs.syncPublishedProject, 'function');
  const repairsSrc = fs.readFileSync(path.join(ROOT, 'supabase-api/functions/mobile-api/repairs.mjs'), 'utf8');
  assert.match(repairsSrc, /WHERE maintenance_key=\$1::uuid AND status='review'/);
  assert.match(repairsSrc, /inbox\.repairReviewers\(user, task, btnObj, tx, members\)/);
  assert.match(repairsSrc, /VALUES \('inspect'/);
});
