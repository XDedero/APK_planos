import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { webcrypto } from 'node:crypto';
import { createInbox } from '../supabase-api/functions/mobile-api/inbox.mjs';

globalThis.crypto ??= webcrypto;
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');

test('inbox.revision throttles pruneExpired/ensureOwnAlerts within 60s while reflecting state updates immediately', async () => {
  let stateRev = 'rev-1';
  let deleteCalls = 0;
  let alertScanCalls = 0;
  const user = { company_id: 'comp-1', username: 'worker_1', role: 'worker', primary_administrator: false, first_name: 'Ana', last_name: 'Op' };
  const q = async (sql) => {
    const s = sql.replace(/\s+/g, ' ').trim();
    if (s.includes('information_schema.columns') && s.includes('created_at')) return [{ ok: 1 }];
    if (s.includes('information_schema.tables') && s.includes('defectrepair')) return [{ ok: 1 }];
    if (s.startsWith('DELETE FROM')) {
      deleteCalls += 1;
      return [];
    }
    if (s.includes('SELECT DISTINCT ON (b.maintenance_key)')) {
      alertScanCalls += 1;
      return [];
    }
    if (s.includes('maintenanceinboxstate')) {
      return [{ day: '2026-12-23', revision: stateRev }];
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
