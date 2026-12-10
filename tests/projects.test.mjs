import test from 'node:test';
import assert from 'node:assert/strict';
import { createProjects } from '../supabase-api/functions/mobile-api/projects.mjs';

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
});
