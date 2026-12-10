/** Direct batched project queries without N+1 per-project SQL loops. */
export function createProjects({ q, table, tenant, mirror, requireValue, getPublications, getRepairs, userId }) {
  function resolveGrant(user, owner, grantRow) {
    if (!['administrator', 'worker'].includes(user.role)) return { level: null, sector_id: '' };
    if (user.primary_administrator || owner === user.username) return { level: 'full', sector_id: '' };
    if (grantRow?.level === 'sector') return { level: 'sector', sector_id: grantRow.sector_id || '' };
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
      q('SELECT project_key, owner_username FROM app_mobile.projects WHERE company_id=$1::uuid', [user.company_id]),
      q(`SELECT username, first_name, last_name FROM ${table(tenantSchema, 'auth_user')} WHERE is_active`),
      q(
        `SELECT p.cloud_origin, p.cloud_key, p.owner_username, u.username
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
    const mobileMap = new Map(mobile.map(row => [row.project_key, row.owner_username]));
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
      const owner = local?.owner_username || local?.username || mobileMap.get(row.association_key) || '';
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
        revision: String(row.excel_date || row.imported_at),
        can_edit: grant.level !== null,
        edit_level: grant.level,
        edit_sector_id: grant.sector_id,
        size: Number(row.size_bytes),
      });
    }
    return result;
  }

  async function project(user, id, { versionOnly = false } = {}) {
    const schema = mirror(user);
    const tenantSchema = tenant(user);
    const [row] = await q(
      `SELECT p.drive_file_id, p.association_key, p.name, p.imported_at, p.size_bytes, w.drive_file_id AS excel_id, w.name AS excel_name, w.updated_at AS excel_date
       FROM ${table(schema, 'pdf_plans')} p
       LEFT JOIN ${table(schema, 'workbook_documents')} w ON w.id=COALESCE(p.workbook_id, p.listing_id)
       WHERE p.drive_file_id=$1 OR p.association_key=$1
       ORDER BY p.imported_at DESC LIMIT 1`,
      [id],
    );
    requireValue(row && row.excel_id, 'El proyecto no existe o no pertenece a esta empresa.', 404);
    const publications = getPublications();
    const repairs = getRepairs();
    const [localRows, mobileRows, source, workbook, state] = await Promise.all([
      q(
        `SELECT p.owner_username, u.username
         FROM ${table(tenantSchema, 'mobileApp_pdfplan')} p
         LEFT JOIN ${table(tenantSchema, 'auth_user')} u ON u.id=p.imported_by_id
         WHERE (p.cloud_origin=$1 OR p.cloud_key=$2) AND p.draft_of_id IS NULL LIMIT 1`,
        [row.drive_file_id, row.association_key],
      ),
      q('SELECT owner_username FROM app_mobile.projects WHERE company_id=$1::uuid AND project_key=$2 LIMIT 1', [user.company_id, row.association_key]),
      publications.metadata(user, row.drive_file_id),
      publications.metadata(user, row.excel_id),
      versionOnly ? Promise.resolve({}) : repairs.projectState(user, row.association_key),
    ]);
    requireValue(!source.trashed && !workbook.trashed, 'El proyecto fue eliminado de la nube.', 404);
    requireValue(
      source.appProperties?.associationKey === row.association_key && workbook.appProperties?.associationKey === row.association_key,
      'El PDF y el Excel no pertenecen al mismo proyecto.',
      409,
    );
    const owner = localRows[0]?.owner_username || localRows[0]?.username || mobileRows[0]?.owner_username || '';
    let ownerName = '';
    if (!versionOnly && owner && owner !== 'remote-owner-unknown') {
      const [u] = await q(`SELECT first_name, last_name, username FROM ${table(tenantSchema, 'auth_user')} WHERE username=$1 AND is_active LIMIT 1`, [owner]);
      ownerName = u ? ([u.first_name, u.last_name].filter(Boolean).join(' ') || owner) : owner;
    }
    const grant = await editGrantFor(user, row.association_key, owner);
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
      revision: String(row.excel_date || row.imported_at),
      can_edit: grant.level !== null,
      edit_level: grant.level,
      edit_sector_id: grant.sector_id,
      size: Number(row.size_bytes),
    };
    return {
      ...baseRow,
      ...state,
      legacy_revision: baseRow.revision,
      revision: await publications.pairRevision(baseRow.projectKey, source, workbook),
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

  return { projects, project, permittedFile };
}
