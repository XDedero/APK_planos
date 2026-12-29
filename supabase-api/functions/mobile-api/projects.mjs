/** Direct batched project queries without N+1 per-project SQL loops. */
import { purgeTenantPlan } from './tenant_cleanup.mjs';

export function createProjects({ db, q, table, tenant, mirror, requireValue, getPublications, getRepairs, getSpareParts = null, userId }) {
  function resolveGrant(user, owner, grantRow) {
    if (!['administrator', 'worker'].includes(user.role)) return { level: null, sector_id: '' };
    if (user.primary_administrator || owner === user.username) return { level: 'full', sector_id: '' };
    if (grantRow?.level === 'sector') return { level: 'sector', sector_id: grantRow.sector_id || '' };
    if (grantRow?.level === 'add') return { level: 'add', sector_id: '' };
    const level = user.role === 'administrator' || grantRow?.level === 'full' ? 'full' : grantRow ? 'add' : null;
    return { level, sector_id: '' };
  }

  async function editGrantFor(user, key, owner) {
    if (!['administrator', 'worker'].includes(user.role)) return { level: null, sector_id: '' };
    if (user.primary_administrator || owner === user.username) return { level: 'full', sector_id: '' };
    const uid = await userId(user);
    if (!uid) return { level: user.role === 'administrator' ? 'full' : null, sector_id: '' };
    const [grant] = await q(
      `SELECT to_jsonb(g)->>'level' AS level, to_jsonb(g)->>'sector_id' AS sector_id
       FROM ${table(tenant(user), 'mobileApp_planeditgrant')} g WHERE user_id=$1 AND cloud_key=$2`,
      [uid, key],
    );
    return resolveGrant(user, owner, grant);
  }

  async function projects(user) {
    const schema = mirror(user);
    const tenantSchema = tenant(user);
    const rows = await q(
      `SELECT p.drive_file_id, p.association_key, p.name, p.imported_at, p.size_bytes, w.drive_file_id AS excel_id, w.name AS excel_name, w.updated_at AS excel_date
       FROM ${table(schema, 'pdf_plans')} p
       LEFT JOIN ${table(schema, 'workbook_documents')} w ON w.id=COALESCE(p.workbook_id, p.listing_id)
       ORDER BY p.imported_at DESC LIMIT 300`,
    );
    const valid = rows.filter(row => row.excel_id);
    if (!valid.length) return [];
    const driveIds = valid.map(row => row.drive_file_id).filter(Boolean);
    const keys = valid.map(row => row.association_key).filter(Boolean);
    const needsGrants = ['administrator', 'worker'].includes(user.role) && !user.primary_administrator;
    const [mobile, userRows, localRows, uid] = await Promise.all([
      q("SELECT project_key, owner_username, (manifest->>'auto_save') AS auto_save FROM app_mobile.projects WHERE company_id=$1::uuid AND deleted_at IS NULL", [user.company_id]),
      q(`SELECT username, first_name, last_name FROM ${table(tenantSchema, 'auth_user')} WHERE is_active`),
      q(
        `SELECT p.cloud_origin, p.cloud_key, p.owner_username, u.username, (to_jsonb(p)->>'auto_save') AS auto_save
         FROM ${table(tenantSchema, 'mobileApp_pdfplan')} p
         LEFT JOIN ${table(tenantSchema, 'auth_user')} u ON u.id=p.imported_by_id
         WHERE (p.cloud_origin = ANY($1) OR p.cloud_key = ANY($2)) AND p.draft_of_id IS NULL`,
        [driveIds, keys],
      ),
      needsGrants ? userId(user) : Promise.resolve(null),
    ]);
    const grantRows = (needsGrants && uid)
      ? await q(
        `SELECT cloud_key, to_jsonb(g)->>'level' AS level, to_jsonb(g)->>'sector_id' AS sector_id
         FROM ${table(tenantSchema, 'mobileApp_planeditgrant')} g WHERE user_id=$1`,
        [uid],
      )
      : [];
    const grantMap = new Map(grantRows.map(row => [row.cloud_key, row]));
    const mobileMap = new Map(mobile.map(row => [row.project_key, row]));
    const byOrigin = new Map();
    const byKey = new Map();
    for (const local of localRows) {
      if (local.cloud_origin && !byOrigin.has(local.cloud_origin)) byOrigin.set(local.cloud_origin, local);
      if (local.cloud_key && !byKey.has(local.cloud_key)) byKey.set(local.cloud_key, local);
    }
    const ownerNames = new Map(userRows.map(u => [u.username, [u.first_name, u.last_name].filter(Boolean).join(' ') || u.username]));
    const result = [];
    const seenIds = new Set();
    const seenKeys = new Set();
    for (const row of valid) {
      if ((row.drive_file_id && seenIds.has(row.drive_file_id)) || (row.association_key && seenKeys.has(row.association_key))) continue;
      if (row.drive_file_id) seenIds.add(row.drive_file_id);
      if (row.association_key) seenKeys.add(row.association_key);
      const local = byOrigin.get(row.drive_file_id) || byKey.get(row.association_key);
      const mobileRow = mobileMap.get(row.association_key);
      const owner = local?.owner_username || local?.username || mobileRow?.owner_username || '';
      const ownerName = !owner || owner === 'remote-owner-unknown' ? '' : (ownerNames.get(owner) || owner);
      const grant = resolveGrant(user, owner, grantMap.get(row.association_key));
      result.push({
        id: row.drive_file_id,
        projectKey: row.association_key,
        name: row.name,
        kind: 'pdf',
        date: row.excel_date || row.imported_at,
        source: row.drive_file_id,
        workbook: row.excel_id,
        owner_username: owner,
        owner_name: ownerName,
        auto_save: true,
        revision: String(row.excel_date || row.imported_at),
        can_edit: grant.level !== null,
        edit_level: grant.level,
        edit_sector_id: grant.sector_id,
        size: Number(row.size_bytes),
      });
    }
    return result;
  }

  function mirrorHashExpr(schema) {
    return `COALESCE((SELECT md5(COALESCE(p.name, '') || '|' || COALESCE(to_jsonb(p)->'display_settings', '{}'::jsonb)::text || '|' || COALESCE((SELECT json_agg(json_build_object('id', m.id, 'page', m.page, 'x', m.x, 'y', m.y, 'label', m.label, 'sheet', m.sheet_name, 'color', m.button_color, 'cat', m.category_id, 'area', m.has_area, 'rx', m.area_radius_x, 'ry', m.area_radius_y, 'shape', m.area_shape, 'scale', m.button_scale, 'desc', m.show_description, 'psrc', m.piece_source, 'sector', to_jsonb(m)->>'sector_id') ORDER BY m.id)::text FROM ${table(schema, 'pdf_markers')} m WHERE m.plan_id = p.id), '[]'))), '')`;
  }

  function tenantHashExpr(tenantSchema) {
    return `COALESCE((SELECT md5(COALESCE(p.name, '') || '|' || COALESCE(to_jsonb(p)->'sectors', '[]'::jsonb)::text || '|' || COALESCE(to_jsonb(p)->'display_settings', '{}'::jsonb)::text || '|' || COALESCE((SELECT json_agg(json_build_object('id', m.id, 'page', m.page, 'x', m.x, 'y', m.y, 'label', m.label, 'sheet', m.sheet_name, 'color', m.button_color, 'cat', m.category_id, 'area', m.has_area, 'rx', m.area_radius_x, 'ry', m.area_radius_y, 'shape', m.area_shape, 'scale', m.button_scale, 'desc', m.show_description, 'descs', m.descriptions, 'psrc', m.piece_source, 'ssheet', m.source_sheet, 'sector', to_jsonb(m)->>'sector_id', 'mkey', m.maintenance_key, 'lm', m.last_maintenance, 'mi', m.maintenance_interval, 'mu', m.maintenance_unit, 'resp', m.maintenance_responsibles, 'sup', m.maintenance_supervisors, 'defects', to_jsonb(m)->'maintenance_defects') ORDER BY m.id)::text FROM ${table(tenantSchema, 'mobileApp_pdfmarker')} m WHERE m.plan_id = p.id), '[]'))), '')`;
  }

  async function pruneOrphanMirrorRow(user, { id, projectKey, workbook, name = '' } = {}) {
    const src = String(id || '').trim();
    const key = String(projectKey || '').trim();
    const wb = String(workbook || '').trim();
    if (!src && !key) return;
    const schema = mirror(user);
    const tenantSchema = tenant(user);
    const spareParts = typeof getSpareParts === 'function' ? getSpareParts() : null;
    const run = async tx => {
      if (tx.unsafe) {
        await tx.unsafe('SELECT pg_advisory_xact_lock(hashtextextended($1, 0))', [user.company_id + '/' + (key || src)]);
        await tx.unsafe(
          `DELETE FROM ${table(schema, 'saved_projects')} WHERE ($1 <> '' AND pdf_drive_file_id=$1) OR ($2 <> '' AND association_key=$2)`,
          [src, key],
        );
        await tx.unsafe(
          `DELETE FROM ${table(schema, 'pdf_plans')} WHERE ($1 <> '' AND drive_file_id=$1) OR ($2 <> '' AND association_key=$2)`,
          [src, key],
        );
        if (wb || key) {
          await tx.unsafe(
            `DELETE FROM ${table(schema, 'workbook_documents')}
             WHERE (($1 <> '' AND drive_file_id=$1) OR ($2 <> '' AND association_key=$2))
               AND NOT EXISTS(SELECT 1 FROM ${table(schema, 'pdf_plans')} WHERE workbook_id=${table(schema, 'workbook_documents')}.id OR listing_id=${table(schema, 'workbook_documents')}.id)
               AND NOT EXISTS(SELECT 1 FROM ${table(schema, 'pdf_markers')} WHERE workbook_id=${table(schema, 'workbook_documents')}.id)
               AND NOT EXISTS(SELECT 1 FROM ${table(schema, 'saved_motors')} WHERE workbook_id=${table(schema, 'workbook_documents')}.id)`,
            [wb, key],
          );
        }
        if (key) {
          await tx.unsafe(
            'DELETE FROM app_mobile.projects WHERE company_id=$1::uuid AND project_key=$2',
            [user.company_id, key],
          );
        }
        await purgeTenantPlan(tx, table, tenantSchema, { projectKey: key, source: src, planName: name, user, spareParts });
      }
    };
    try {
      if (db?.begin) await db.begin(run);
    } catch (err) {
      console.warn('pruneOrphanMirrorRow skipped', err instanceof Error ? err.message : String(err));
    }
  }

  async function project(user, id, { versionOnly = false } = {}) {
    const schema = mirror(user);
    const tenantSchema = tenant(user);
    const [row] = await q(
      `SELECT p.drive_file_id, p.association_key, p.name, p.imported_at, p.size_bytes, w.drive_file_id AS excel_id, w.name AS excel_name, w.updated_at AS excel_date,
              ${mirrorHashExpr(schema)} AS mirror_meta_hash
       FROM ${table(schema, 'pdf_plans')} p
       LEFT JOIN ${table(schema, 'workbook_documents')} w ON w.id=COALESCE(p.workbook_id, p.listing_id)
       WHERE p.drive_file_id=$1 OR p.association_key=$1
       ORDER BY p.imported_at DESC LIMIT 1`,
      [id],
    );
    requireValue(row && row.excel_id, 'El proyecto no existe o no pertenece a esta empresa.', 404);
    const publications = getPublications();
    const repairs = getRepairs();
    const fetchMetaOrNull = async fileId => {
      try {
        return await publications.metadata(user, fileId);
      } catch (err) {
        if (err?.status === 404) return null;
        throw err;
      }
    };
    const [localRows, mobileRows, source, workbook, state] = await Promise.all([
      q(
        `SELECT p.owner_username, u.username, (to_jsonb(p)->>'auto_save') AS auto_save,
                ${tenantHashExpr(tenantSchema)} AS tenant_meta_hash
         FROM ${table(tenantSchema, 'mobileApp_pdfplan')} p
         LEFT JOIN ${table(tenantSchema, 'auth_user')} u ON u.id=p.imported_by_id
         WHERE (p.cloud_origin=$1 OR p.cloud_key=$2) AND p.draft_of_id IS NULL
         ORDER BY (p.cloud_key=$2) DESC, p.id DESC LIMIT 1`,
        [row.drive_file_id, row.association_key],
      ),
      q(
        `SELECT owner_username, (manifest->>'auto_save') AS auto_save${versionOnly ? '' : ", files->'workbook_sheet_cache' AS sheet_cache"}
         FROM app_mobile.projects WHERE company_id=$1::uuid AND project_key=$2 AND deleted_at IS NULL LIMIT 1`,
        [user.company_id, row.association_key],
      ),
      fetchMetaOrNull(row.drive_file_id),
      fetchMetaOrNull(row.excel_id),
      versionOnly ? Promise.resolve({}) : repairs.projectState(user, row.association_key),
    ]);
    if (!source || !workbook || source.trashed || workbook.trashed) {
      await pruneOrphanMirrorRow(user, { id: row.drive_file_id, projectKey: row.association_key, workbook: row.excel_id, name: row.name });
      requireValue(false, 'El proyecto fue eliminado de la nube.', 404);
    }
    requireValue(
      source.appProperties?.associationKey === row.association_key && workbook.appProperties?.associationKey === row.association_key,
      'El PDF y el Excel no pertenecen al mismo proyecto.',
      409,
    );
    const owner = localRows[0]?.owner_username || localRows[0]?.username || mobileRows[0]?.owner_username || '';
    const needOwnerName = !versionOnly && owner && owner !== 'remote-owner-unknown';
    const [ownerRows, grant] = await Promise.all([
      needOwnerName
        ? q(`SELECT first_name, last_name, username FROM ${table(tenantSchema, 'auth_user')} WHERE username=$1 AND is_active LIMIT 1`, [owner])
        : Promise.resolve([]),
      editGrantFor(user, row.association_key, owner),
    ]);
    const ownerName = needOwnerName
      ? (ownerRows[0] ? ([ownerRows[0].first_name, ownerRows[0].last_name].filter(Boolean).join(' ') || owner) : owner)
      : '';
    const baseRow = {
      id: row.drive_file_id,
      projectKey: row.association_key,
      name: row.name,
      kind: 'pdf',
      date: row.excel_date || row.imported_at,
      source: row.drive_file_id,
      workbook: row.excel_id,
      owner_username: owner,
      owner_name: ownerName,
      auto_save: true,
      revision: String(row.excel_date || row.imported_at),
      can_edit: grant.level !== null,
      edit_level: grant.level,
      edit_sector_id: grant.sector_id,
      size: Number(row.size_bytes),
    };
    const metadataRevision = localRows[0]?.tenant_meta_hash || row.mirror_meta_hash || '';
    const sheetCache = !versionOnly ? mobileRows[0]?.sheet_cache : null;
    const cachedSheetHashes = (sheetCache && workbook.md5Checksum && sheetCache.md5 === workbook.md5Checksum && sheetCache.hashes && typeof sheetCache.hashes === 'object')
      ? sheetCache.hashes
      : undefined;
    return {
      ...baseRow,
      ...state,
      legacy_revision: baseRow.revision,
      revision: await publications.pairRevision(baseRow.projectKey, source, workbook),
      metadata_revision: metadataRevision,
      source_md5: source.md5Checksum || '',
      source_size: Number(source.size || row.size_bytes || 0),
      workbook_md5: workbook.md5Checksum || '',
      workbook_size: Number(workbook.size || 0),
      supports_sheet_delta: true,
      ...(cachedSheetHashes ? { sheet_hashes: cachedSheetHashes } : {}),
      sourceMetadata: source,
      workbookMetadata: workbook,
    };
  }

  async function permittedFile(user, id) {
    requireValue(/^[A-Za-z0-9_-]{8,128}$/.test(id), 'Referencia de archivo no válida.');
    const schema = mirror(user);
    const direct = await q(
      `SELECT 1 FROM ${table(schema, 'pdf_plans')} p
       LEFT JOIN ${table(schema, 'workbook_documents')} w ON w.id=COALESCE(p.workbook_id, p.listing_id)
       WHERE (p.drive_file_id=$1 AND w.drive_file_id IS NOT NULL)
          OR (w.drive_file_id=$1 AND p.id IS NOT NULL)
       LIMIT 1`,
      [id],
    );
    if (direct.length) return;
    const archiveRow = await q("SELECT 1 FROM app_mobile.projects WHERE company_id=$1::uuid AND deleted_at IS NULL AND (files->'archive'->>'id'=$2 OR files->'source'->>'id'=$2 OR files->'workbook'->>'id'=$2) LIMIT 1", [user.company_id, id]);
    if (archiveRow.length) return;
    const catalog = await q('SELECT 1 FROM app_mobile.catalogs WHERE company_id=$1::uuid AND file_id=$2 LIMIT 1', [user.company_id, id]);
    if (catalog.length) return;
    const currentCatalog = await q(`SELECT 1 FROM ${table(schema, 'piece_library_registry')} WHERE singleton AND drive_file_id=$1 LIMIT 1`, [id]);
    requireValue(currentCatalog.length, 'El archivo no pertenece a los proyectos autorizados.', 403);
  }

  async function resolveBaseProject(user, id) {
    const schema = mirror(user);
    const tenantSchema = tenant(user);
    const [row] = await q(
      `SELECT p.drive_file_id, p.association_key, p.name, p.imported_at, p.size_bytes, w.drive_file_id AS excel_id, w.name AS excel_name, w.updated_at AS excel_date,
              ${mirrorHashExpr(schema)} AS mirror_meta_hash
       FROM ${table(schema, 'pdf_plans')} p
       LEFT JOIN ${table(schema, 'workbook_documents')} w ON w.id=COALESCE(p.workbook_id, p.listing_id)
       WHERE p.drive_file_id=$1 OR p.association_key=$1
       ORDER BY p.imported_at DESC LIMIT 1`,
      [id],
    );
    requireValue(row && row.excel_id, 'El proyecto no existe o no pertenece a esta empresa.', 404);
    const [localRows, mobileRows] = await Promise.all([
      q(
        `SELECT p.id AS plan_id, p.owner_username, u.username, (to_jsonb(p)->>'auto_save') AS auto_save,
                ${tenantHashExpr(tenantSchema)} AS tenant_meta_hash
         FROM ${table(tenantSchema, 'mobileApp_pdfplan')} p
         LEFT JOIN ${table(tenantSchema, 'auth_user')} u ON u.id=p.imported_by_id
         WHERE (p.cloud_origin=$1 OR p.cloud_key=$2) AND p.draft_of_id IS NULL
         ORDER BY (p.cloud_key=$2) DESC, p.id DESC LIMIT 1`,
        [row.drive_file_id, row.association_key],
      ),
      q(
        "SELECT owner_username, revision::text AS app_revision, (manifest->>'auto_save') AS auto_save FROM app_mobile.projects WHERE company_id=$1::uuid AND project_key=$2 AND deleted_at IS NULL LIMIT 1",
        [user.company_id, row.association_key],
      ),
    ]);
    const owner = localRows[0]?.owner_username || localRows[0]?.username || mobileRows[0]?.owner_username || '';
    const autoSave = true;
    const appRevision = mobileRows[0]?.app_revision || String(row.excel_date || row.imported_at || '');
    const metadataRevision = localRows[0]?.tenant_meta_hash || row.mirror_meta_hash || '';
    return { schema, tenantSchema, row, owner, autoSave, appRevision, planId: localRows[0]?.plan_id ?? null, metadataRevision };
  }

  async function liveState(user, id) {
    const { tenantSchema, row, owner, autoSave, appRevision, planId, metadataRevision } = await resolveBaseProject(user, id);
    const grant = await editGrantFor(user, row.association_key, owner);
    let liveRevision = '';
    let archivedRevision = '';
    if (planId != null) {
      const [liveTable] = await q(
        "SELECT 1 FROM information_schema.tables WHERE table_schema=$1 AND table_name='mobileApp_liveplanstate'",
        [tenantSchema],
      );
      if (liveTable) {
        const [liveRow] = await q(
          `SELECT revision::text AS revision, archived_revision::text AS archived_revision
           FROM ${table(tenantSchema, 'mobileApp_liveplanstate')} WHERE pdf_plan_id=$1 LIMIT 1`,
          [planId],
        );
        liveRevision = liveRow?.revision || '';
        archivedRevision = liveRow?.archived_revision || '';
      }
    }
    const baseContentRev = `${row.drive_file_id}:${row.excel_id}:${appRevision}:${row.excel_date || ''}:${archivedRevision}`;
    const contentRevision = metadataRevision ? `${baseContentRev}:${metadataRevision}` : baseContentRev;
    const combinedRevision = `${autoSave ? 1 : 0}:${liveRevision || appRevision}:${contentRevision}`;
    return {
      id: row.drive_file_id,
      projectKey: row.association_key,
      name: row.name,
      auto_save: autoSave,
      revision: combinedRevision,
      content_revision: contentRevision,
      binary_revision: baseContentRev,
      metadata_revision: metadataRevision,
      source: row.drive_file_id,
      workbook: row.excel_id,
      date: row.excel_date || row.imported_at,
      can_edit: grant.level !== null,
      edit_level: grant.level,
      edit_sector_id: grant.sector_id,
    };
  }

  async function setAutoSave(user, id, value) {
    requireValue(typeof value?.auto_save === 'boolean', 'Indique si desea mantener el auto guardado.', 400);
    requireValue(value.auto_save === true, 'El auto guardado es obligatorio en todos los planos y no puede desactivarse.', 400);
    const enabled = true;
    const { tenantSchema, row, owner, planId } = await resolveBaseProject(user, id);
    const allowed = user.role === 'administrator' || user.primary_administrator || (owner && owner === user.username);
    requireValue(allowed, 'Solo el propietario o un administrador puede cambiar el auto guardado.', 403);
    const uid = await userId(user);
    const nextRevision = crypto.randomUUID();
    const run = async tx => {
      const cols = await tx.unsafe(
        "SELECT column_name FROM information_schema.columns WHERE table_schema=$1 AND table_name='mobileApp_pdfplan' AND column_name='auto_save'",
        [tenantSchema],
      );
      let planIds = [];
      if (cols.some(col => col.column_name === 'auto_save')) {
        const updatedPlans = await tx.unsafe(
          `UPDATE ${table(tenantSchema, 'mobileApp_pdfplan')} SET auto_save=$2 WHERE (cloud_key=$1 OR cloud_origin=$3) AND draft_of_id IS NULL RETURNING id`,
          [row.association_key, enabled, row.drive_file_id],
        );
        planIds = updatedPlans.map(r => r.id).filter(v => v != null);
      }
      if (!planIds.length && planId != null) planIds = [planId];
      if (enabled && planIds.length) {
        await tx.unsafe(
          `UPDATE ${table(tenantSchema, 'mobileApp_pdfplan')} SET draft_version='permission_changed' WHERE draft_of_id = ANY($1::bigint[])`,
          [planIds],
        );
      }
      await tx.unsafe(
        `UPDATE app_mobile.projects
         SET manifest=jsonb_set(COALESCE(manifest,'{}'::jsonb), '{auto_save}', to_jsonb($3::boolean), true),
             revision=$4::uuid, updated_at=now()
         WHERE company_id=$1::uuid AND project_key=$2 AND deleted_at IS NULL`,
        [user.company_id, row.association_key, enabled, nextRevision],
      );
      const targetPlanId = planIds[0] ?? null;
      if (targetPlanId != null) {
        const liveTable = await tx.unsafe(
          "SELECT 1 FROM information_schema.tables WHERE table_schema=$1 AND table_name='mobileApp_liveplanstate'",
          [tenantSchema],
        );
        if (liveTable.length) {
          const livePlanTable = table(tenantSchema, 'mobileApp_liveplanstate');
          await tx.unsafe(
            `INSERT INTO ${livePlanTable}(pdf_plan_id, revision, archived_revision, editor_id)
             VALUES($1, 1, 1, $2)
             ON CONFLICT (pdf_plan_id) DO UPDATE
             SET revision = ${livePlanTable}.revision + 1,
                 archived_revision = ${livePlanTable}.revision + 1,
                 editor_id = COALESCE(EXCLUDED.editor_id, ${livePlanTable}.editor_id)`,
            [targetPlanId, uid ?? null],
          );
        }
      }
    };
    if (db?.begin) await db.begin(run);
    else await run({ unsafe: q });
    return { auto_save: enabled, id: row.drive_file_id, projectKey: row.association_key, revision: nextRevision };
  }

  async function recentTombstones(user) {
    const tenantSchema = tenant(user);
    const [activeRows, mobileDeleted, deletedTable] = await Promise.all([
      q("SELECT project_key, updated_at::text AS updated_at FROM app_mobile.projects WHERE company_id=$1::uuid AND deleted_at IS NULL", [user.company_id]),
      q("SELECT project_key AS cloud_key, COALESCE(files->'source'->>'id', '') AS cloud_origin, deleted_at::text AS deleted_at FROM app_mobile.projects WHERE company_id=$1::uuid AND deleted_at IS NOT NULL ORDER BY deleted_at DESC LIMIT 200", [user.company_id]),
      q("SELECT 1 FROM information_schema.tables WHERE table_schema=$1 AND table_name='mobileApp_deletedplanrecord'", [tenantSchema]),
    ]);
    const activeUpdated = new Map((activeRows || []).map(r => [r.project_key, Date.parse(r.updated_at || '') || 0]));
    let recordDeleted = [];
    if (deletedTable?.length) {
      recordDeleted = await q(
        `SELECT COALESCE(cloud_key, '') AS cloud_key, COALESCE(cloud_origin, '') AS cloud_origin, deleted_at::text AS deleted_at
         FROM ${table(tenantSchema, 'mobileApp_deletedplanrecord')}
         ORDER BY deleted_at DESC, id DESC LIMIT 200`,
      );
    }
    const seen = new Set();
    const deleted = [];
    for (const row of [...(mobileDeleted || []), ...(recordDeleted || [])]) {
      const cloud_key = row?.cloud_key || '';
      const cloud_origin = row?.cloud_origin || '';
      const deleted_at = row?.deleted_at || '';
      if (!cloud_key && !cloud_origin) continue;
      if (cloud_key && activeUpdated.has(cloud_key)) {
        const activeTs = activeUpdated.get(cloud_key);
        const delTs = Date.parse(deleted_at) || 0;
        if (activeTs > delTs) continue;
      }
      const dedupeKey = `${cloud_key}|${cloud_origin}`;
      if (seen.has(dedupeKey)) continue;
      seen.add(dedupeKey);
      deleted.push({ cloud_key, cloud_origin, deleted_at });
    }
    return deleted;
  }

  async function catalogRevisionHash(activeProjects, deleted) {
    const payload = JSON.stringify([
      activeProjects.map(p => [p.projectKey || '', p.id || '', p.revision || '']).sort((a, b) => (a[0] + a[1]).localeCompare(b[0] + b[1])),
      deleted.map(d => [d.cloud_key || '', d.cloud_origin || '', d.deleted_at || '']).sort((a, b) => (a[0] + a[1]).localeCompare(b[0] + b[1])),
    ]);
    const buf = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(payload));
    return Array.from(new Uint8Array(buf)).map(n => n.toString(16).padStart(2, '0')).join('');
  }

  async function projectsWithMeta(user, { verifyDrive = false } = {}) {
    const [rawProjects, tombstones] = await Promise.all([
      projects(user),
      recentTombstones(user),
    ]);
    const deleted = [...tombstones];
    const deletedKeys = new Set(deleted.map(d => d.cloud_key).filter(Boolean));
    const deletedOrigins = new Set(deleted.map(d => d.cloud_origin).filter(Boolean));
    let active = rawProjects.filter(item =>
      !(item.projectKey && deletedKeys.has(item.projectKey))
      && !(item.id && deletedOrigins.has(item.id)),
    );
    if (verifyDrive && active.length) {
      const publications = getPublications();
      const kept = [];
      const concurrency = 8;
      for (let i = 0; i < active.length; i += concurrency) {
        const batch = active.slice(i, i + concurrency);
        const checks = await Promise.all(batch.map(async item => {
          try {
            const [src, wb] = await Promise.all([
              publications.metadata(user, item.id),
              item.workbook ? publications.metadata(user, item.workbook) : Promise.resolve({ trashed: false }),
            ]);
            if (src?.trashed || wb?.trashed) return { item, trashed: true };
            return { item, trashed: false };
          } catch (err) {
            if (err?.status === 404) return { item, trashed: true };
            // Transient network/503 errors never hide active plans.
            return { item, trashed: false };
          }
        }));
        for (const check of checks) {
          if (check.trashed) {
            await pruneOrphanMirrorRow(user, {
              id: check.item.id,
              projectKey: check.item.projectKey,
              workbook: check.item.workbook,
              name: check.item.name,
            });
            deleted.push({
              cloud_key: check.item.projectKey || '',
              cloud_origin: check.item.id || '',
              deleted_at: new Date().toISOString(),
            });
          } else {
            kept.push(check.item);
          }
        }
      }
      active = kept;
    }
    const catalog_revision = await catalogRevisionHash(active, deleted);
    const can_delete_plans = Boolean(user.primary_administrator || user.can_delete_plans);
    return {
      projects: active.map(item => ({ ...item, can_delete: can_delete_plans })),
      deleted,
      can_delete_plans,
      catalog_revision,
    };
  }

  async function computeMetadataRevision(user, tx, { tenantPlanId = null, mirrorPlanId = null } = {}) {
    const queryFn = (text, args = []) => tx ? tx.unsafe(text, args) : q(text, args);
    if (tenantPlanId != null) {
      const tenantSchema = tenant(user);
      const [row] = await queryFn(
        `SELECT ${tenantHashExpr(tenantSchema)} AS hash FROM ${table(tenantSchema, 'mobileApp_pdfplan')} p WHERE p.id=$1 LIMIT 1`,
        [tenantPlanId],
      );
      if (row?.hash) return row.hash;
    }
    if (mirrorPlanId != null) {
      const schema = mirror(user);
      const [row] = await queryFn(
        `SELECT ${mirrorHashExpr(schema)} AS hash FROM ${table(schema, 'pdf_plans')} p WHERE p.id=$1 LIMIT 1`,
        [mirrorPlanId],
      );
      if (row?.hash) return row.hash;
    }
    return '';
  }

  return { projects, projectsWithMeta, project, liveState, setAutoSave, permittedFile, computeMetadataRevision };
}
