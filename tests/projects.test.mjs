import test from 'node:test';
import assert from 'node:assert/strict';
import { webcrypto } from 'node:crypto';
import { createProjects } from '../supabase-api/functions/mobile-api/projects.mjs';

globalThis.crypto ??= webcrypto;

function makeHarness() {
  const queries = [];
  const pdfRows = Array.from({ length: 25 }, (_, i) => ({
    drive_file_id: `drive_pdf_${i}`,
    association_key: `project_${String(i).padStart(32, '0')}`,
    name: `Plano ${i}.pdf`,
    imported_at: '2026-12-10T10:00:00Z',
    excel_id: `drive_xls_${i}`,
    excel_name: `Plano ${i}.xlsx`,
    excel_date: '2026-12-10T11:00:00Z',
    size_bytes: 12345 + i,
  }));

  const q = async (sql, params = []) => {
    queries.push({ sql, params });
    if (sql.includes('FROM "public"."pdf_plans" p') && sql.includes('ORDER BY p.imported_at DESC LIMIT 300')) {
      return pdfRows;
    }
    if (sql.includes('FROM "public"."pdf_plans" p') && sql.includes('ORDER BY p.imported_at DESC LIMIT 1')) {
      return pdfRows.filter(r => r.drive_file_id === params[0] || r.association_key === params[0]);
    }
    if (sql.includes('SELECT project_key, owner_username FROM app_mobile.projects')) {
      return pdfRows.map(r => ({ project_key: r.association_key, owner_username: 'owner_1' }));
    }
    if (sql.includes('mobileApp_pdfplan')) {
      return [{ cloud_origin: 'drive_pdf_0', cloud_key: pdfRows[0].association_key, owner_username: 'worker_a', username: 'worker_a' }];
    }
    if (sql.includes('auth_user') && sql.includes('WHERE username=$1')) {
      return [{ username: params[0], first_name: 'Owner', last_name: 'One' }];
    }
    if (sql.includes('FROM "tenant_a"."auth_user"')) {
      return [{ id: 7, username: 'worker_a', first_name: 'Worker', last_name: 'A' }];
    }
    if (sql.includes('mobileApp_planeditgrant')) {
      return [
        { cloud_key: pdfRows[1].association_key, level: 'sector', sector_id: 'sec-9' },
        { cloud_key: pdfRows[2].association_key, level: 'full', sector_id: '' },
      ];
    }
    if (sql.includes('WHERE (p.drive_file_id=$1 AND w.drive_file_id IS NOT NULL)')) {
      return pdfRows.some(r => r.drive_file_id === params[0] || r.excel_id === params[0]) ? [{ '?column?': 1 }] : [];
    }
    return [];
  };

  const api = createProjects({
    q,
    table: (s, t) => `"${s}"."${t}"`,
    tenant: () => 'tenant_a',
    mirror: () => 'public',
    requireValue: (cond, msg, status = 400) => {
      if (!cond) {
        const err = new Error(msg);
        err.status = status;
        throw err;
      }
    },
    getPublications: () => ({
      metadata: async (_user, id) => ({
        id,
        trashed: false,
        appProperties: { associationKey: pdfRows[3].association_key },
        md5Checksum: 'a'.repeat(32),
      }),
      pairRevision: async (key) => `rev:${key}`,
    }),
    getRepairs: () => ({
      projectState: async () => ({ active_repairs: [], resolved_defects: [], latest_maintenances: [] }),
    }),
    userId: async () => 7,
  });

  return { api, queries, pdfRows };
}

test('projects() avoids N+1 SQL loops across 25 plans and preserves sector grants', async () => {
  const { api, queries, pdfRows } = makeHarness();
  const worker = { company_id: 'comp-1', username: 'worker_a', role: 'worker', primary_administrator: false };
  const list = await api.projects(worker);
  assert.equal(list.length, 25);
  assert.ok(queries.length <= 6, `Expected <= 6 SQL queries, got ${queries.length}`);
  assert.equal(list[0].can_edit, true);
  assert.equal(list[0].edit_level, 'full');
  assert.equal(list[1].edit_level, 'sector');
  assert.equal(list[1].edit_sector_id, 'sec-9');
  assert.equal(list[2].edit_level, 'full');
  assert.equal(list[4].can_edit, false);
  assert.equal(list[4].id, pdfRows[4].drive_file_id);
});

test('project() fetches only the target project directly without scanning all 300 rows', async () => {
  const { api, queries } = makeHarness();
  const worker = { company_id: 'comp-1', username: 'worker_a', role: 'worker', primary_administrator: false };
  const item = await api.project(worker, 'drive_pdf_3');
  assert.equal(item.id, 'drive_pdf_3');
  assert.equal(item.revision, `rev:${item.projectKey}`);
  assert.ok(queries.length <= 6, `Expected <= 6 SQL queries, got ${queries.length}`);
  assert.equal(queries.some(item => item.sql.includes('LIMIT 300')), false);
});

test('permittedFile() authorizes project PDFs/workbooks in 1 direct SQL query', async () => {
  const { api, queries } = makeHarness();
  const user = { company_id: 'comp-1', username: 'viewer', role: 'viewer', primary_administrator: false };
  await api.permittedFile(user, 'drive_xls_12');
  assert.equal(queries.length, 1);
  await assert.rejects(api.permittedFile(user, 'missing_file_id_123'), err => err.status === 403);
});

test('projects() uses minimal column select, filters drafts, and deduplicates duplicate keys', async () => {
  const { api, queries, pdfRows } = makeHarness();
  // Push a stale duplicate row sharing the same association_key as pdfRows[0].
  pdfRows.push({
    ...pdfRows[0],
    drive_file_id: 'drive_pdf_0_stale',
    imported_at: '2026-12-09T08:00:00Z',
  });
  const worker = { company_id: 'comp-1', username: 'worker_a', role: 'worker', primary_administrator: false };
  const list = await api.projects(worker);
  assert.equal(list.length, 25);
  assert.equal(list.filter(item => item.projectKey === pdfRows[0].association_key).length, 1);
  assert.equal(list[0].id, 'drive_pdf_0');

  const mainSql = queries.find(entry => entry.sql.includes('ORDER BY p.imported_at DESC LIMIT 300')).sql;
  assert.equal(mainSql.includes('SELECT p.*'), false);
  assert.ok(mainSql.includes('p.drive_file_id'));
  const localSql = queries.find(entry => entry.sql.includes('FROM "tenant_a"."mobileApp_pdfplan"')).sql;
  assert.ok(localSql.includes('AND p.draft_of_id IS NULL'));
});

test('project(versionOnly) skips repairs state and auth_user lookup', async () => {
  const queries = [];
  let repairCalls = 0;
  const row = {
    drive_file_id: 'drive_pdf_3',
    association_key: `project_${'3'.padStart(32, '0')}`,
    name: 'Plano 3.pdf',
    imported_at: '2026-12-10T10:00:00Z',
    excel_id: 'drive_xls_3',
    excel_name: 'Plano 3.xlsx',
    excel_date: '2026-12-10T11:00:00Z',
    size_bytes: 12345,
  };
  const api = createProjects({
    q: async (sql) => {
      queries.push(sql);
      if (sql.includes('FROM "public"."pdf_plans" p')) return [row];
      if (sql.includes('mobileApp_pdfplan')) return [{ owner_username: 'owner_1', username: 'owner_1' }];
      if (sql.includes('mobileApp_planeditgrant')) return [{ cloud_key: row.association_key, level: 'full', sector_id: '' }];
      return [];
    },
    table: (s, t) => `"${s}"."${t}"`,
    tenant: () => 'tenant_a',
    mirror: () => 'public',
    requireValue: (cond, msg, status = 400) => {
      if (!cond) {
        const err = new Error(msg);
        err.status = status;
        throw err;
      }
    },
    getPublications: () => ({
      metadata: async (_user, id) => ({ id, trashed: false, appProperties: { associationKey: row.association_key } }),
      pairRevision: async (key) => `rev:${key}`,
    }),
    getRepairs: () => ({
      projectState: async () => { repairCalls += 1; return { active_repairs: ['x'] }; },
    }),
    userId: async () => 7,
  });
  const worker = { company_id: 'comp-1', username: 'worker_a', role: 'worker', primary_administrator: false };
  const result = await api.project(worker, 'drive_pdf_3', { versionOnly: true });
  assert.equal(repairCalls, 0);
  assert.equal(queries.some(sql => sql.includes('auth_user') && sql.includes('WHERE username=$1')), false);
  assert.equal(result.revision, `rev:${row.association_key}`);
  assert.equal(result.legacy_revision, row.excel_date);
  assert.equal(result.can_edit, true);
  assert.equal(result.auto_save, true);
});

test('projects(), liveState(), and setAutoSave() handle auto_save and mobileApp_liveplanstate schema', async () => {
  const row = {
    drive_file_id: 'drive_pdf_9',
    association_key: `project_${'9'.padStart(32, '0')}`,
    name: 'Plano 9.pdf',
    imported_at: '2026-12-10T10:00:00Z',
    excel_id: 'drive_xls_9',
    excel_name: 'Plano 9.xlsx',
    excel_date: '2026-12-10T11:00:00Z',
    size_bytes: 555,
  };
  let localPlan = { id: 42, plan_id: 42, cloud_origin: row.drive_file_id, cloud_key: row.association_key, owner_username: 'owner_1', username: 'owner_1', auto_save: 'false' };
  let appProject = { company_id: 'comp-1', project_key: row.association_key, owner_username: 'owner_1', app_revision: 'rev-1', auto_save: 'false', manifest: {} };
  let liveStateRow = { pdf_plan_id: 42, revision: '1', archived_revision: '1', editor_id: 7 };
  const queries = [];

  const execSql = async (sql, args = []) => {
    queries.push({ sql, args });
    const s = sql.replace(/\s+/g, ' ').trim();
    if (s.includes('FROM "public"."pdf_plans" p')) return [row];
    if (s.includes('FROM "tenant_a"."mobileApp_pdfplan"')) return [localPlan];
    if (s.includes('FROM app_mobile.projects')) return [appProject];
    if (s.includes('FROM "tenant_a"."auth_user"')) return [{ username: 'owner_1', first_name: 'Owner', last_name: 'Uno' }];
    if (s.includes('information_schema.tables') && s.includes('mobileApp_liveplanstate')) return [{ ok: 1 }];
    if (s.includes('information_schema.columns') && s.includes("column_name='auto_save'")) return [{ column_name: 'auto_save' }];
    if (s.includes('FROM "tenant_a"."mobileApp_liveplanstate"')) return [liveStateRow];
    if (s.startsWith('UPDATE "tenant_a"."mobileApp_pdfplan" SET auto_save=')) {
      localPlan.auto_save = String(args[1]);
      return [{ id: localPlan.id }];
    }
    if (s.startsWith('UPDATE app_mobile.projects SET manifest=')) {
      appProject.auto_save = String(args[2]);
      appProject.app_revision = args[3];
      return [];
    }
    if (s.includes('INSERT INTO "tenant_a"."mobileApp_liveplanstate"')) {
      assert.ok(s.includes('pdf_plan_id'));
      assert.equal(s.includes('cad_plan_id'), false);
      assert.equal(s.includes('cloud_key'), false);
      const next = String(Number(liveStateRow.revision) + 1);
      liveStateRow.revision = next;
      liveStateRow.archived_revision = next;
      liveStateRow.editor_id = args[1];
      return [];
    }
    return [];
  };

  const api = createProjects({
    db: { begin: async fn => fn({ unsafe: execSql }) },
    q: execSql,
    table: (s, t) => `"${s}"."${t}"`,
    tenant: () => 'tenant_a',
    mirror: () => 'public',
    requireValue: (cond, msg, status = 400) => {
      if (!cond) {
        const err = new Error(msg);
        err.status = status;
        throw err;
      }
    },
    getPublications: () => ({ metadata: async () => ({}), pairRevision: async () => 'rev' }),
    getRepairs: () => ({ projectState: async () => ({}) }),
    userId: async () => 7,
  });

  const owner = { company_id: 'comp-1', username: 'owner_1', role: 'worker', primary_administrator: false };
  const viewer = { company_id: 'comp-1', username: 'viewer_1', role: 'viewer', primary_administrator: false };

  const beforeLive = await api.liveState(owner, 'drive_pdf_9');
  assert.equal(beforeLive.auto_save, true);
  assert.match(beforeLive.revision, /^1:1:/);

  await assert.rejects(api.setAutoSave(viewer, 'drive_pdf_9', { auto_save: true }), err => err.status === 403);
  await assert.rejects(api.setAutoSave(owner, 'drive_pdf_9', { auto_save: 'yes' }), err => err.status === 400);
  await assert.rejects(api.setAutoSave(owner, 'drive_pdf_9', { auto_save: false }), err => err.status === 400);

  const toggled = await api.setAutoSave(owner, 'drive_pdf_9', { auto_save: true });
  assert.equal(toggled.auto_save, true);
  assert.equal(liveStateRow.revision, '2');

  const afterLive = await api.liveState(owner, 'drive_pdf_9');
  assert.equal(afterLive.auto_save, true);
  assert.match(afterLive.revision, /^1:2:/);

  const listed = await api.projects(owner);
  assert.equal(listed[0].auto_save, true);
});

test('project() and liveState() propagate metadata_revision without exceeding query budget', async () => {
  const row = {
    drive_file_id: 'drive_pdf_meta',
    association_key: `project_${'m'.padStart(32, '0')}`,
    name: 'Plano Meta.pdf',
    imported_at: '2026-12-10T10:00:00Z',
    excel_id: 'drive_xls_meta',
    excel_name: 'Plano Meta.xlsx',
    excel_date: '2026-12-10T11:00:00Z',
    size_bytes: 777,
    mirror_meta_hash: 'mirrorhash123',
  };
  let tenantHash = 'tenanthash_v1';
  const queries = [];
  const execSql = async (sql) => {
    queries.push(sql);
    const s = sql.replace(/\s+/g, ' ').trim();
    if (s.includes('FROM "public"."pdf_plans" p')) return [row];
    if (s.includes('FROM "tenant_a"."mobileApp_pdfplan"')) {
      return [{ id: 88, plan_id: 88, owner_username: 'owner_1', username: 'owner_1', auto_save: 'true', tenant_meta_hash: tenantHash }];
    }
    if (s.includes('FROM app_mobile.projects')) return [{ company_id: 'comp-1', project_key: row.association_key, owner_username: 'owner_1', app_revision: 'rev-1', auto_save: 'true' }];
    if (s.includes('FROM "tenant_a"."auth_user"')) return [{ username: 'owner_1', first_name: 'Owner', last_name: 'Meta' }];
    if (s.includes('information_schema.tables')) return [];
    return [];
  };
  const api = createProjects({
    q: execSql,
    table: (s, t) => `"${s}"."${t}"`,
    tenant: () => 'tenant_a',
    mirror: () => 'public',
    requireValue: (cond, msg, status = 400) => { if (!cond) throw Object.assign(new Error(msg), { status }); },
    getPublications: () => ({ metadata: async (_u, id) => ({ id, trashed: false, appProperties: { associationKey: row.association_key } }), pairRevision: async () => 'pair-const' }),
    getRepairs: () => ({ projectState: async () => ({}) }),
    userId: async () => 7,
  });
  const worker = { company_id: 'comp-1', username: 'owner_1', role: 'worker', primary_administrator: false };
  const p1 = await api.project(worker, 'drive_pdf_meta', { versionOnly: true });
  assert.equal(p1.revision, 'pair-const');
  assert.equal(p1.metadata_revision, 'tenanthash_v1');
  assert.ok(queries.length <= 6);

  tenantHash = 'tenanthash_v2';
  const l2 = await api.liveState(worker, 'drive_pdf_meta');
  assert.equal(l2.metadata_revision, 'tenanthash_v2');
  assert.ok(l2.content_revision.endsWith(':tenanthash_v2'));
  assert.ok(queries.some(sql => sql.includes('ORDER BY (p.cloud_key=$2) DESC, p.id DESC LIMIT 1')));
  assert.ok(queries.some(sql => sql.includes("'defects', to_jsonb(m)->'maintenance_defects'") && sql.includes("'id', m.id")));
});

test('projectsWithMeta filters tombstones, returns catalog_revision, and detects trashed Drive files', async () => {
  const { pdfRows } = makeHarness();
  const deletedRows = [
    { cloud_key: pdfRows[1].association_key, cloud_origin: pdfRows[1].drive_file_id, deleted_at: '2026-12-20T12:00:00Z' },
  ];
  const recordRows = [
    { cloud_key: pdfRows[2].association_key, cloud_origin: pdfRows[2].drive_file_id, deleted_at: '2026-12-21T12:00:00Z' },
  ];
  const makeApi = (hasDeletedTable, trashedIds = new Set()) => createProjects({
    q: async (sql) => {
      if (sql.includes('FROM "public"."pdf_plans" p') && sql.includes('ORDER BY p.imported_at DESC LIMIT 300')) return pdfRows.slice(0, 5);
      if (sql.includes('deleted_at IS NULL') && sql.includes('updated_at::text')) return [];
      if (sql.includes('deleted_at IS NOT NULL')) return deletedRows;
      if (sql.includes("table_name='mobileApp_deletedplanrecord'")) return hasDeletedTable ? [{ '?column?': 1 }] : [];
      if (sql.includes('FROM "tenant_a"."mobileApp_deletedplanrecord"')) return recordRows;
      if (sql.includes('SELECT project_key, owner_username')) return [];
      if (sql.includes('mobileApp_pdfplan')) return [];
      if (sql.includes('auth_user')) return [];
      return [];
    },
    table: (s, t) => `"${s}"."${t}"`,
    tenant: () => 'tenant_a',
    mirror: () => 'public',
    requireValue: (cond, msg, status = 400) => { if (!cond) { const e = new Error(msg); e.status = status; throw e; } },
    getPublications: () => ({
      metadata: async (_user, id) => ({ id, trashed: trashedIds.has(id) }),
      pairRevision: async (key) => `rev:${key}`,
    }),
    getRepairs: () => ({ projectState: async () => ({}) }),
    userId: async () => 7,
  });

  const admin = { company_id: 'comp-1', username: 'owner', role: 'administrator', primary_administrator: true };
  const first = await makeApi(true).projectsWithMeta(admin);
  assert.equal(first.projects.length, 3);
  assert.equal(first.deleted.length, 2);
  assert.match(first.catalog_revision, /^[a-f0-9]{64}$/);

  const withoutDeletedTable = await makeApi(false).projectsWithMeta(admin);
  assert.equal(withoutDeletedTable.projects.length, 4);
  assert.equal(withoutDeletedTable.deleted.length, 1);

  const verified = await makeApi(true, new Set([pdfRows[3].drive_file_id])).projectsWithMeta(admin, { verifyDrive: true });
  assert.equal(verified.projects.length, 2);
  assert.equal(verified.deleted.length, 3);
  assert.notEqual(verified.catalog_revision, first.catalog_revision);
});

test('projectsWithMeta and project() prune orphan mirror, app_mobile, and tenant rows when Drive confirms 404/trashed', async () => {
  const { pdfRows } = makeHarness();
  const txStatements = [];
  const makeApi = (metaFn) => createProjects({
    db: { begin: async fn => fn({ unsafe: async (sql, args) => {
      txStatements.push({ sql, args });
      if (sql.includes('information_schema.tables') || sql.includes('information_schema.columns')) return [{ ok: 1 }];
      if (sql.startsWith('SELECT id FROM "tenant_a"."mobileApp_pdfplan"') && sql.includes('cloud_key=')) return [{ id: 501 }];
      if (sql.startsWith('SELECT id FROM "tenant_a"."mobileApp_pdfplan"') && sql.includes('draft_of_id')) return [{ id: 501 }, { id: 502 }];
      return [];
    } }) },
    q: async (sql, args) => {
      if (sql.includes('FROM "public"."pdf_plans" p') && sql.includes('ORDER BY p.imported_at DESC LIMIT 300')) return [pdfRows[0]];
      if (sql.includes('FROM "public"."pdf_plans" p') && sql.includes('ORDER BY p.imported_at DESC LIMIT 1')) return [pdfRows[0]];
      if (sql.includes('deleted_at IS NULL') && sql.includes('updated_at::text')) return [];
      if (sql.includes('deleted_at IS NOT NULL')) return [];
      if (sql.includes("table_name='mobileApp_deletedplanrecord'")) return [];
      if (sql.includes('mobileApp_pdfplan')) return [];
      if (sql.includes('auth_user')) return [];
      return [];
    },
    table: (s, t) => `"${s}"."${t}"`,
    tenant: () => 'tenant_a',
    mirror: () => 'public',
    requireValue: (cond, msg, status = 400) => { if (!cond) { const e = new Error(msg); e.status = status; throw e; } },
    getPublications: () => ({ metadata: metaFn, pairRevision: async (key) => `rev:${key}` }),
    getRepairs: () => ({ projectState: async () => ({}) }),
    userId: async () => 7,
  });

  const admin = { company_id: 'comp-1', username: 'owner', role: 'administrator', primary_administrator: true };
  // Transient 503 must NEVER delete mirror rows
  const transient = await makeApi(async () => { const e = new Error('temp'); e.status = 503; throw e; }).projectsWithMeta(admin, { verifyDrive: true });
  assert.equal(transient.projects.length, 1);
  assert.equal(txStatements.length, 0);

  // Confirmed 404 in verifyDrive prunes mirror, app_mobile.projects, and tenant FK children before mobileApp_pdfplan
  const missing = await makeApi(async () => { const e = new Error('gone'); e.status = 404; throw e; }).projectsWithMeta(admin, { verifyDrive: true });
  assert.equal(missing.projects.length, 0);
  const idx = pred => txStatements.findIndex(s => pred(s.sql));
  assert.ok(idx(s => s.includes('DELETE FROM "public"."pdf_plans"')) >= 0);
  assert.ok(idx(s => s.includes('DELETE FROM "public"."saved_projects"')) >= 0);
  assert.ok(idx(s => s.includes('DELETE FROM app_mobile.projects')) >= 0);
  const iMarker = idx(s => s.includes('DELETE FROM "tenant_a"."mobileApp_pdfmarker"'));
  const iSaved = idx(s => s.includes('DELETE FROM "tenant_a"."mobileApp_savedproject"'));
  const iLive = idx(s => s.includes('DELETE FROM "tenant_a"."mobileApp_liveplanstate"'));
  const iRole = idx(s => s.includes('DELETE FROM "tenant_a"."mobileApp_planrole_pdf_plans"'));
  const iDraft = idx(s => s.includes('DELETE FROM "tenant_a"."mobileApp_pdfplan"') && s.includes('draft_of_id IS NOT NULL'));
  const iParent = idx(s => s.includes('DELETE FROM "tenant_a"."mobileApp_pdfplan"') && !s.includes('draft_of_id IS NOT NULL'));
  assert.ok(iMarker >= 0 && iSaved >= 0 && iLive >= 0 && iRole >= 0 && iDraft >= 0 && iParent >= 0);
  assert.ok(iMarker < iParent && iSaved < iParent && iLive < iParent && iRole < iParent && iDraft < iParent);
  assert.equal(txStatements[iParent].sql.includes("COALESCE(source,'')=''"), false);

  // Confirmed trashed in project() also prunes orphan mirror + app_mobile + tenant rows and returns 404
  txStatements.length = 0;
  await assert.rejects(
    makeApi(async (_u, id) => ({ id, trashed: true })).project(admin, pdfRows[0].drive_file_id),
    err => err.status === 404,
  );
  assert.ok(txStatements.some(s => s.sql.includes('DELETE FROM "public"."pdf_plans"')));
  assert.ok(txStatements.some(s => s.sql.includes('DELETE FROM app_mobile.projects')));
  assert.ok(txStatements.some(s => s.sql.includes('DELETE FROM "tenant_a"."mobileApp_liveplanstate"')));
});
