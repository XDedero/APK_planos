/** Defect alerts, repair assignments, independent validation, and repair history. */
import {deleteNotificationsSafe} from './tenant_cleanup.mjs';

const dates = "to_char(now() AT TIME ZONE 'America/Santiago','YYYY-MM-DD')";
const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const driveId = /^[A-Za-z0-9_-]{8,128}$/;
const photoLimit = 5 * 1024 * 1024;
const migratedSchemas = new Set();

export function createRepairs({db, q, table, tenant, drive, credentials, requireValue: check, PublicError, inbox, directory, recipientKeyFor, spareParts = null}) {
  const model = (user, name) => table(tenant(user), 'mobileApp_' + name);
  const query = (tx, text, args = []) => tx ? tx.unsafe(text, args) : q(text, args);
  const displayName = row => [row.first_name, row.last_name].filter(Boolean).join(' ') || row.username;

  async function hasTables(user, tx) {
    const schema = tenant(user);
    if (migratedSchemas.has(schema)) return true;
    const rows = await query(tx, `SELECT 1 FROM information_schema.tables
      WHERE table_schema=$1 AND table_name='mobileApp_defectrepair'`, [schema]);
    if (rows.length) migratedSchemas.add(schema);
    return rows.length > 0;
  }

  const knownTables = new Set();
  const noticeCreatedAtCache = new Map();

  async function hasNotificationCreatedAt(user, tx) {
    if (inbox?.hasCreatedAtColumn) {
      return inbox.hasCreatedAtColumn(user, tx);
    }
    const schema = tenant(user);
    if (!noticeCreatedAtCache.has(schema)) {
      const rows = await query(tx, "SELECT 1 FROM information_schema.columns WHERE table_schema=$1 AND table_name='mobileApp_maintenancenotification' AND column_name='created_at'", [schema]);
      noticeCreatedAtCache.set(schema, Boolean(rows?.length));
    }
    return noticeCreatedAtCache.get(schema);
  }

  async function hasTable(user, name, tx) {
    const key = `${tenant(user)}:${name}`;
    if (knownTables.has(key)) return true;
    const rows = await query(tx, `SELECT 1 FROM information_schema.tables
      WHERE table_schema=$1 AND table_name=$2`, [tenant(user), name]);
    if (rows.length) knownTables.add(key);
    return rows.length > 0;
  }

  const markerColumnsCache = new Map();

  async function markerColumns(user, tx) {
    const schema = tenant(user);
    const cached = markerColumnsCache.get(schema);
    if (cached) return cached;
    const rows = await query(tx, `SELECT column_name FROM information_schema.columns
      WHERE table_schema=$1 AND table_name='mobileApp_pdfmarker' AND column_name IN ('sector_id','maintenance_defects')`,
      [schema]);
    const result = new Set(rows.map(row => row.column_name));
    if (result.size === 2) markerColumnsCache.set(schema, result);
    return result;
  }

  const autoSaveColumns = new Set();

  async function hasPlanAutoSave(user, tx) {
    const schema = tenant(user);
    if (autoSaveColumns.has(schema)) return true;
    const rows = await query(tx, `SELECT column_name FROM information_schema.columns
      WHERE table_schema=$1 AND table_name='mobileApp_pdfplan' AND column_name='auto_save'`, [schema]);
    if (rows.some(r => r.column_name === 'auto_save')) {
      autoSaveColumns.add(schema);
      return true;
    }
    return false;
  }

  function nextDate(isoDate, interval, unit) {
    const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(isoDate || '');
    if (!match || !Number.isInteger(interval) || interval < 1) return null;
    const year = Number(match[1]), month = Number(match[2]), day = Number(match[3]);
    if (unit === 'days') {
      const value = new Date(Date.UTC(year, month - 1, day + interval));
      return value.toISOString().slice(0, 10);
    }
    if (unit === 'weeks') {
      const value = new Date(Date.UTC(year, month - 1, day + interval * 7));
      return value.toISOString().slice(0, 10);
    }
    if (unit !== 'months' && unit !== 'years') return null;
    const months = unit === 'years' ? interval * 12 : interval;
    const total = year * 12 + (month - 1) + months;
    const nextYear = Math.floor(total / 12);
    const nextMonth = (total % 12) + 1;
    const maxDay = new Date(Date.UTC(nextYear, nextMonth, 0)).getUTCDate();
    const nextDay = Math.min(day, maxDay);
    return `${String(nextYear).padStart(4, '0')}-${String(nextMonth).padStart(2, '0')}-${String(nextDay).padStart(2, '0')}`;
  }

  function formatUrgency(value) {
    return Number.isInteger(value) ? `${value},0` : String(value).replace('.', ',');
  }

  function sameDefect(a, b) {
    if (!a || !b) return false;
    return a.key === b.key && a.value === b.value && a.urgency === b.urgency &&
      (a.recipient || '') === (b.recipient || '') && (a.repair_id || '') === (b.repair_id || '');
  }

  function sameDefects(left, right) {
    if (left.length !== right.length) return false;
    return left.every((row, index) => sameDefect(row, right[index]));
  }

  function normalizeDefects(raw, priorDefects, resolvedIds, activeRepairs, user) {
    if (!Array.isArray(raw)) return [];
    const previous = new Map((priorDefects || []).map(row => [String(row.key || '').toLowerCase(), row]));
    const keys = new Set();
    const result = [];
    for (const row of raw) {
      if (!row || typeof row !== 'object') continue;
      const key = typeof row.key === 'string' ? row.key.trim() : '';
      const value = typeof row.value === 'string' ? row.value.trim() : '';
      const urgency = row.urgency;
      if (!key || key.length > 100 || !value || value.length > 2000) {
        throw new PublicError('Los desperfectos del botón no son válidos.');
      }
      if (keys.has(key.toLowerCase())) {
        throw new PublicError('Registra cada pieza una sola vez.');
      }
      keys.add(key.toLowerCase());
      if (typeof urgency !== 'number' || !Number.isFinite(urgency) || urgency < 1 || urgency > 10) {
        throw new PublicError('Indica una urgencia entre 1 y 10.');
      }
      const recipient = typeof row.recipient === 'string' && row.recipient.length <= 64 ? row.recipient : '';
      const cleaned = {key, value, urgency, recipient};
      if (row.repair_id) {
        check(uuid.test(String(row.repair_id)), 'La referencia del arreglo no es válida.');
        const repairId = String(row.repair_id);
        if (resolvedIds.has(repairId)) continue;
        const old = previous.get(key.toLowerCase());
        if (activeRepairs.has(repairId) || old?.repair_id !== repairId) {
          if (old?.repair_id !== repairId) {
            check(user.role === 'administrator', 'Solo los administradores pueden asignar arreglos.', 403);
          }
          cleaned.repair_id = repairId;
        }
      }
      result.push(cleaned);
    }
    return result;
  }

  async function projectState(user, projectKey) {
    const latestExists = await hasTable(user, 'mobileApp_latestmaintenance');
    let latest_maintenances = [];
    if (latestExists) {
      const pdfTableExists = await hasTable(user, 'mobileApp_pdfplan');
      latest_maintenances = pdfTableExists
        ? await q(`WITH keys AS (
            SELECT b.maintenance_key FROM ${model(user, 'pdfmarker')} b
            JOIN ${model(user, 'pdfplan')} p ON p.id=b.plan_id
            WHERE p.cloud_key=$1 AND p.draft_of_id IS NULL AND b.maintenance_key IS NOT NULL
            UNION
            SELECT (m->>'maintenance_key')::uuid FROM app_mobile.projects p,
              jsonb_array_elements(p.manifest->'markers') AS m
            WHERE p.company_id=$2::uuid AND p.project_key=$1 AND p.deleted_at IS NULL
              AND m->>'maintenance_key' ~ '^[0-9a-fA-F-]{36}$'
          )
          SELECT l.maintenance_key::text AS maintenance_key, l.title, l.description, l.performed_on::text AS performed_on,
            coalesce(to_jsonb(l)->'used_parts', '[]'::jsonb) AS used_parts
          FROM ${model(user, 'latestmaintenance')} l JOIN keys k ON k.maintenance_key=l.maintenance_key`,
          [projectKey, user.company_id])
        : [];
    }
    if (!await hasTables(user)) {
      return {active_repairs: [], resolved_defects: [], latest_maintenances};
    }
    const [active_repairs, resolved] = await Promise.all([
      q(`SELECT id::text AS id, maintenance_key::text AS maintenance_key, plan_key, plan_name, button_name, piece, defect,
           assigner_name, assignee_name, status, attempt, performed_on::text AS performed_on, title, description,
           maintenance_title, maintenance_description, maintenance_result, repair_feedback, maintenance_feedback
         FROM ${model(user, 'defectrepair')} WHERE plan_key=$1 AND status <> 'done'`, [projectKey]),
      q(`SELECT id::text AS id FROM ${model(user, 'resolveddefect')} LIMIT 5000`),
    ]);
    return {active_repairs, resolved_defects: resolved.map(row => row.id), latest_maintenances};
  }

  async function syncPublishedProject(user, tx, op, files, revision) {
    if (!(await hasTable(user, 'mobileApp_pdfplan', tx)) || !(await hasTable(user, 'mobileApp_pdfmarker', tx))) {
      return;
    }
    const m = op.payload.manifest;
    const cols = await markerColumns(user, tx);
    const hasSector = cols.has('sector_id');
    const hasDefects = cols.has('maintenance_defects');
    const hasAutoSave = await hasPlanAutoSave(user, tx);
    const autoSave = true;
    const tablesReady = await hasTables(user, tx);

    const hasSavedTable = await hasTable(user, 'mobileApp_savedproject', tx);
    const [existingPlan] = await tx.unsafe(`SELECT id, cloud_key, workbook_id, COALESCE(source, '') AS source${
      hasSavedTable
        ? `, EXISTS(SELECT 1 FROM ${model(user, 'savedproject')} sp WHERE sp.pdf_plan_id = p.id) AS has_saved`
        : ', false AS has_saved'
    } FROM ${model(user, 'pdfplan')} p
      WHERE cloud_key=$1 OR (cloud_origin=$2 AND draft_of_id IS NULL)
      ORDER BY (cloud_key=$1) DESC, id DESC LIMIT 1 FOR UPDATE`, [op.entity, files.source.id]);

    let priorMarkers = [];
    if (existingPlan) {
      priorMarkers = await tx.unsafe(`SELECT id, page, x, y, label, sheet_name AS sheet, maintenance_key::text AS maintenance_key,
        last_maintenance::text AS last_maintenance, next_maintenance::text AS next_maintenance,
        maintenance_responsibles, maintenance_supervisors, button_creator
        ${hasDefects ? ', maintenance_defects' : ''} FROM ${model(user, 'pdfmarker')} WHERE plan_id=$1 ORDER BY id`, [existingPlan.id]);
    } else {
      const [priorProject] = await tx.unsafe(`SELECT manifest FROM app_mobile.projects
        WHERE company_id=$1::uuid AND project_key=$2 AND deleted_at IS NULL`, [user.company_id, op.entity]);
      priorMarkers = Array.isArray(priorProject?.manifest?.markers) ? priorProject.manifest.markers : [];
    }

    const [ownerRow] = op.payload.owner_username && op.payload.owner_username !== 'remote-owner-unknown'
      ? await tx.unsafe(`SELECT id FROM ${table(tenant(user), 'auth_user')} WHERE username=$1 LIMIT 1`, [op.payload.owner_username])
      : [];
    const ownerUid = ownerRow?.id ?? null;
    const workbookVersion = `${files.workbook.id}:${files.workbook.modifiedTime || revision}`;
    const baseStatePayload = {
      mobile_workbook: {
        excel_id: files.workbook.id,
        sha256: op.payload?.files?.workbook?.sha256 || files.workbook.sha256Checksum || '',
        md5: files.workbook.md5Checksum || op.payload?.files?.workbook?.md5 || '',
        version: workbookVersion,
        modified_time: files.workbook.modifiedTime || '',
      },
    };
    const srcSha = String(files.source?.sha256Checksum || op.payload?.files?.source?.sha256 || '').toLowerCase();
    const wbSha = String(files.workbook?.sha256Checksum || op.payload?.files?.workbook?.sha256 || '').toLowerCase();
    if (srcSha && wbSha) {
      baseStatePayload.drive_checksums = [op.entity, files.source.id, srcSha, files.workbook.id, wbSha];
    }
    if (files.source?.version && files.workbook?.version) {
      baseStatePayload.drive_pair = [op.entity, files.source.id, String(files.source.version), files.workbook.id, String(files.workbook.version)];
    }
    const mobileBaseState = db.json(baseStatePayload);
    let planId;
    if (existingPlan) {
      // Preserve cloud_origin only when this row actually has a local PDF source
      // or a SavedProject archive. Empty-source stubs must keep cloud_origin=''
      // so the PWA restores the real PDF from Drive instead of serving HTTP 404.
      const effectiveOrigin = (existingPlan.source || existingPlan.has_saved) ? files.source.id : '';
      if (hasAutoSave) {
        await tx.unsafe(`UPDATE ${model(user, 'pdfplan')}
          SET cloud_key=$2, cloud_origin=$3, cloud_workbook_version=$4, name=$5, owner_username=$6, size=$7,
              pages=$8::jsonb, sectors=$9::jsonb, display_settings=$10::jsonb, auto_save=$11, cloud_base_state=$12::jsonb, cloud_snapshot=NULL
          WHERE id=$1`,
          [existingPlan.id, op.entity, effectiveOrigin, workbookVersion, op.payload.name, op.payload.owner_username || '',
           op.payload.files.source.size, db.json(op.payload.pages), db.json(m.sectors || []), db.json(m.display_settings || {}), autoSave, mobileBaseState]);
      } else {
        await tx.unsafe(`UPDATE ${model(user, 'pdfplan')}
          SET cloud_key=$2, cloud_origin=$3, cloud_workbook_version=$4, name=$5, owner_username=$6, size=$7,
              pages=$8::jsonb, sectors=$9::jsonb, display_settings=$10::jsonb, cloud_base_state=$11::jsonb, cloud_snapshot=NULL
          WHERE id=$1`,
          [existingPlan.id, op.entity, effectiveOrigin, workbookVersion, op.payload.name, op.payload.owner_username || '',
           op.payload.files.source.size, db.json(op.payload.pages), db.json(m.sectors || []), db.json(m.display_settings || {}), mobileBaseState]);
      }
      planId = existingPlan.id;
    } else {
      if (hasAutoSave) {
        const [inserted] = await tx.unsafe(`INSERT INTO ${model(user, 'pdfplan')}
          (name, source, size, imported_at, pages, imported_by_id, listing_id, workbook_id, cloud_snapshot,
           cloud_key, cloud_origin, cloud_workbook_version, owner_username, cloud_base_state, display_settings, sectors, auto_save,
           draft_dirty, draft_markers, draft_of_id, draft_user_id, draft_version)
          VALUES ($1, '', $2, now(), $3::jsonb, $4, NULL, NULL, NULL, $5, '', $6, $7, $11::jsonb, $8::jsonb, $9::jsonb, $10,
                  false, '{}'::jsonb, NULL, NULL, '') RETURNING id`,
          [op.payload.name, op.payload.files.source.size, db.json(op.payload.pages), ownerUid, op.entity,
           workbookVersion, op.payload.owner_username || '', db.json(m.display_settings || {}), db.json(m.sectors || []), autoSave, mobileBaseState]);
        planId = inserted.id;
      } else {
        const [inserted] = await tx.unsafe(`INSERT INTO ${model(user, 'pdfplan')}
          (name, source, size, imported_at, pages, imported_by_id, listing_id, workbook_id, cloud_snapshot,
           cloud_key, cloud_origin, cloud_workbook_version, owner_username, cloud_base_state, display_settings, sectors,
           draft_dirty, draft_markers, draft_of_id, draft_user_id, draft_version)
          VALUES ($1, '', $2, now(), $3::jsonb, $4, NULL, NULL, NULL, $5, '', $6, $7, $10::jsonb, $8::jsonb, $9::jsonb,
                  false, '{}'::jsonb, NULL, NULL, '') RETURNING id`,
          [op.payload.name, op.payload.files.source.size, db.json(op.payload.pages), ownerUid, op.entity,
           workbookVersion, op.payload.owner_username || '', db.json(m.display_settings || {}), db.json(m.sectors || []), mobileBaseState]);
        planId = inserted.id;
      }
    }

    const hasLatestTable = await hasTable(user, 'mobileApp_latestmaintenance', tx);
    const [resolvedRows, activeRepairRows, latestRows] = await Promise.all([
      tablesReady ? tx.unsafe(`SELECT id::text AS id FROM ${model(user, 'resolveddefect')}`) : Promise.resolve([]),
      tablesReady ? tx.unsafe(`SELECT id::text AS id, maintenance_key::text AS maintenance_key FROM ${model(user, 'defectrepair')} WHERE status <> 'done'`) : Promise.resolve([]),
      hasLatestTable ? tx.unsafe(`SELECT maintenance_key::text AS maintenance_key, performed_on::text AS performed_on FROM ${model(user, 'latestmaintenance')}`) : Promise.resolve([]),
    ]);
    const resolvedIds = new Set(resolvedRows.map(r => r.id));
    const activeRepairs = new Map(activeRepairRows.map(r => [r.id, r]));
    const latestMap = new Map(latestRows.map(r => [r.maintenance_key, r.performed_on]));

    await tx.unsafe(`DELETE FROM ${model(user, 'pdfmarker')} WHERE plan_id=$1`, [planId]);

    const unmatched = [...priorMarkers];
    const takePrior = marker => {
      let index = marker.maintenance_key
        ? unmatched.findIndex(item => item.maintenance_key && item.maintenance_key === marker.maintenance_key)
        : -1;
      if (index < 0) {
        index = unmatched.findIndex(item => item.page === marker.page && (item.sheet || '') === (marker.sheet || '') && (item.label || '') === (marker.label || ''));
      }
      if (index < 0) {
        index = unmatched.findIndex(item => item.page === marker.page && item.x === marker.x && item.y === marker.y);
      }
      return index >= 0 ? unmatched.splice(index, 1)[0] : null;
    };

    const categoryPairs = new Map();
    for (const b of m.markers) {
      if (b.category_id && uuid.test(String(b.category_id)) && typeof b.category_name === 'string') {
        const key = `${String(b.category_id).toLowerCase()}|${b.category_name.toLowerCase()}`;
        if (!categoryPairs.has(key)) categoryPairs.set(key, {id: b.category_id, name: b.category_name});
      }
    }
    const catById = new Map();
    const catByName = new Map();
    if (categoryPairs.size) {
      const uniqueCats = [...categoryPairs.values()];
      const insArgs = [];
      const insTuples = uniqueCats.map(c => {
        const base = insArgs.length;
        insArgs.push(c.id, c.name);
        return `($${base + 1}::uuid, $${base + 2}, false)`;
      });
      await tx.unsafe(`INSERT INTO ${model(user, 'buttoncategory')}(id, name, maintenance_required)
        VALUES ${insTuples.join(', ')} ON CONFLICT DO NOTHING`, insArgs);
      const ids = [...new Set(uniqueCats.map(c => c.id))];
      const names = [...new Set(uniqueCats.map(c => c.name.toLowerCase()))];
      const foundCats = await tx.unsafe(`SELECT id::text AS id, lower(name) AS lname FROM ${model(user, 'buttoncategory')}
        WHERE id = ANY($1::uuid[]) OR lower(name) = ANY($2::text[])`, [ids, names]);
      for (const row of foundCats) {
        if (row?.id) catById.set(String(row.id).toLowerCase(), row.id);
        if (typeof row?.lname === 'string') catByName.set(row.lname.toLowerCase(), row.id);
      }
    }

    const markerFields = [
      'plan_id', 'page', 'x', 'y', 'label', 'sheet_name', 'workbook_id', 'category_id',
      'has_area', 'area_radius_x', 'area_radius_y', 'area_color', 'area_shape',
      'button_color', 'show_description', 'piece_source', 'button_scale',
      'source_output', 'source_sheet', 'source_revision', 'source_workbook_id', 'descriptions',
      'button_creator', 'last_maintenance', 'maintenance_interval', 'maintenance_key',
      'maintenance_unit', 'next_maintenance', 'maintenance_responsibles', 'maintenance_supervisors',
    ];
    if (hasSector) markerFields.push('sector_id');
    if (hasDefects) markerFields.push('maintenance_defects');

    const castFor = (name, pos) => {
      if (['category_id', 'maintenance_key'].includes(name)) return `$${pos}::uuid`;
      if (['last_maintenance', 'next_maintenance'].includes(name)) return `$${pos}::date`;
      if (['descriptions', 'maintenance_responsibles', 'maintenance_supervisors', 'maintenance_defects'].includes(name)) return `$${pos}::jsonb`;
      return `$${pos}`;
    };

    const sameJsonList = (a, b) => JSON.stringify(a ?? null) === JSON.stringify(b ?? null);
    const markerRows = [];
    const defectChanges = [];
    const scheduleChanges = [];
    const remainingMarkers = [];
    for (let index = 0; index < m.markers.length; index++) {
      const b = m.markers[index];
      const prior = takePrior(b);
      let categoryId = null;
      if (b.category_id && uuid.test(String(b.category_id)) && typeof b.category_name === 'string') {
        categoryId = catById.get(String(b.category_id).toLowerCase()) || catByName.get(b.category_name.toLowerCase()) || null;
      }

      let maintenanceKey = b.maintenance_key && uuid.test(String(b.maintenance_key)) ? String(b.maintenance_key) : null;
      let lastDate = null, interval = null, unit = '', nextDue = null;
      if (b.maintenance && typeof b.maintenance === 'object') {
        lastDate = b.maintenance.last_date || null;
        interval = b.maintenance.interval ?? null;
        unit = b.maintenance.unit || '';
        if (lastDate && interval && unit) {
          const approved = maintenanceKey ? latestMap.get(maintenanceKey) : null;
          if (approved && approved > lastDate) lastDate = approved;
          nextDue = nextDate(lastDate, interval, unit);
        }
        if (!maintenanceKey && nextDue) maintenanceKey = crypto.randomUUID();
      }
      const priorDefects = Array.isArray(prior?.maintenance_defects) ? prior.maintenance_defects : [];
      const cleanedDefects = normalizeDefects(b.maintenance_defects || [], priorDefects, resolvedIds, activeRepairs, user);
      if (cleanedDefects.some(row => row.repair_id) && !maintenanceKey) {
        maintenanceKey = crypto.randomUUID();
      }
      b.maintenance_defects = cleanedDefects;
      if (maintenanceKey) b.maintenance_key = maintenanceKey;

      const responsibles = Array.isArray(b.maintenance_responsibles) ? b.maintenance_responsibles : null;
      const supervisors = Array.isArray(b.maintenance_supervisors) ? b.maintenance_supervisors : null;
      const creator = typeof b.button_creator === 'string' ? b.button_creator.slice(0, 150) : (op.payload.owner_username || user.username || '');
      const buttonName = (b.label || '').trim() || `Botón ${index + 1}`;
      remainingMarkers.push({maintenanceKey, label: (b.label || '').trim()});

      const values = [
        planId, b.page, b.x, b.y, b.label || '', b.sheet || '', b.sheet ? (existingPlan?.workbook_id ?? null) : null, categoryId,
        !!b.has_area, b.area_radius_x ?? null, b.area_radius_y ?? null, b.area_color || 'rgba(59, 130, 246, 0.25)', b.area_shape || 'ellipse',
        b.button_color || '', !!b.show_description, !!b.piece_source, b.button_scale ?? 1,
        '', '', null, null, b.descriptions ? db.json(b.descriptions) : null,
        creator, lastDate, interval, maintenanceKey,
        unit, nextDue, responsibles ? db.json(responsibles) : null, supervisors ? db.json(supervisors) : null,
      ];
      if (hasSector) values.push(b.sector_id ?? null);
      if (hasDefects) values.push(db.json(cleanedDefects));
      markerRows.push(values);

      if (!sameDefects(priorDefects, cleanedDefects)) {
        defectChanges.push({
          buttonName, maintenanceKey, planName: op.payload.name, planKey: op.entity,
          priorDefects, afterDefects: cleanedDefects,
        });
      }

      const priorLast = prior?.last_maintenance ?? prior?.maintenance?.last_date ?? null;
      const priorDue = prior?.next_maintenance ?? null;
      const priorResp = Array.isArray(prior?.maintenance_responsibles) ? prior.maintenance_responsibles : null;
      const priorSup = Array.isArray(prior?.maintenance_supervisors) ? prior.maintenance_supervisors : null;
      const priorKey = prior?.maintenance_key || null;
      const priorCreator = typeof prior?.button_creator === 'string' ? prior.button_creator : null;
      const priorLabel = (prior?.label || '').trim();
      const schedChanged = Boolean(maintenanceKey) && (
        !prior
        || priorKey !== maintenanceKey
        || priorLast !== lastDate
        || priorDue !== nextDue
        || !sameJsonList(priorResp, responsibles)
        || !sameJsonList(priorSup, supervisors)
        || (priorCreator !== null && priorCreator !== creator)
        || (Boolean(nextDue) && priorLabel !== (b.label || '').trim())
      );
      if (schedChanged) {
        scheduleChanges.push({
          buttonName, maintenanceKey, lastDate, nextDue, responsibles, supervisors, creator,
          categoryName: typeof b.category_name === 'string' ? b.category_name : '',
          prior: prior ? {
            maintenanceKey: priorKey,
            lastDate: priorLast,
            nextDue: priorDue,
            responsibles: priorResp,
            supervisors: priorSup,
            creator: priorCreator ?? creator,
          } : null,
        });
      }
    }

    for (let offset = 0; offset < markerRows.length; offset += 50) {
      const chunk = markerRows.slice(offset, offset + 50);
      const args = [];
      const tuples = chunk.map(row => {
        const base = args.length;
        args.push(...row);
        return `(${markerFields.map((name, idx) => castFor(name, base + idx + 1)).join(',')})`;
      });
      await tx.unsafe(`INSERT INTO ${model(user, 'pdfmarker')}(${markerFields.join(',')}) VALUES${tuples.join(',')}`, args);
    }

    if (unmatched.length) {
      await purgeDeletedButtons(user, tx, {
        planName: op.payload.name,
        remainingMarkers,
        deletedMarkers: unmatched,
        tablesReady,
        hasLatestTable,
      });
    }

    if (tablesReady && defectChanges.length) {
      await notifyDefects(user, tx, defectChanges);
    }

    if (scheduleChanges.length) {
      await syncButtonAlerts(user, tx, {
        planName: op.payload.name,
        ownerUid,
        ownerUsername: op.payload.owner_username || '',
        scheduleChanges,
        latestMap,
      });
    }

    if (planId != null && await hasTable(user, 'mobileApp_liveplanstate', tx)) {
      const livePlanTable = model(user, 'liveplanstate');
      await tx.unsafe(`INSERT INTO ${livePlanTable}(pdf_plan_id, revision, archived_revision, editor_id)
        VALUES ($1, 1, 1, $2)
        ON CONFLICT (pdf_plan_id) DO UPDATE
        SET revision=${livePlanTable}.revision + 1,
            archived_revision=${livePlanTable}.revision + 1,
            editor_id=COALESCE(EXCLUDED.editor_id, ${livePlanTable}.editor_id)`,
        [planId, ownerUid]);
    }
    return planId;
  }

  async function purgeDeletedButtons(user, tx, {planName, remainingMarkers, deletedMarkers, tablesReady, hasLatestTable}) {
    if (!deletedMarkers?.length) return;
    const hasNotif = await hasTable(user, 'mobileApp_maintenancenotification', tx);
    const hasSub = await hasTable(user, 'mobileApp_maintenancesubmission', tx);
    const stillLiveKeys = new Set(remainingMarkers.map(item => item.maintenanceKey).filter(Boolean));
    const candidateKeys = [...new Set(deletedMarkers.map(item => item.maintenance_key).filter(k => k && uuid.test(String(k))))];
    if (candidateKeys.length) {
      const liveOther = await tx.unsafe(
        `SELECT DISTINCT b.maintenance_key::text AS mk
         FROM ${model(user, 'pdfmarker')} b
         JOIN ${model(user, 'pdfplan')} p ON p.id=b.plan_id
         WHERE p.draft_of_id IS NULL AND b.maintenance_key = ANY($1::uuid[])`,
        [candidateKeys],
      );
      for (const row of (liveOther || [])) {
        if (row?.mk) stillLiveKeys.add(String(row.mk));
      }
    }
    const remainingLabels = new Set(remainingMarkers.map(item => String(item.label || '').toLowerCase()).filter(Boolean));
    const touched = new Set();

    for (const deleted of deletedMarkers) {
      const key = deleted.maintenance_key && uuid.test(String(deleted.maintenance_key)) ? String(deleted.maintenance_key) : null;
      const exclusiveKey = Boolean(key && !stillLiveKeys.has(key));
      const defectRepairIds = (Array.isArray(deleted.maintenance_defects) ? deleted.maintenance_defects : [])
        .map(row => row?.repair_id)
        .filter(id => id && uuid.test(String(id)))
        .map(String);

      if (tablesReady && (defectRepairIds.length || exclusiveKey)) {
        let repairWhere = '';
        let repairArgs = [];
        if (defectRepairIds.length && exclusiveKey) {
          repairWhere = 'id = ANY($1::uuid[]) OR maintenance_key=$2::uuid';
          repairArgs = [defectRepairIds, key];
        } else if (defectRepairIds.length) {
          repairWhere = 'id = ANY($1::uuid[])';
          repairArgs = [defectRepairIds];
        } else {
          repairWhere = 'maintenance_key=$1::uuid';
          repairArgs = [key];
        }
        const repairs = await tx.unsafe(
          `SELECT id::text AS id, status, assignee_id, assigned_by_id
           FROM ${model(user, 'defectrepair')} WHERE ${repairWhere} FOR UPDATE`,
          repairArgs,
        );
        const allRepairIds = (repairs || []).map(r => r.id).filter(Boolean);
        if (hasNotif && allRepairIds.length) {
          const removedRep = await deleteNotificationsSafe(
            tx, table, tenant(user), 'repair_id = ANY($1::uuid[])', [allRepairIds], {returning: 'recipient_id'},
          );
          for (const row of (removedRep || [])) if (row?.recipient_id) touched.add(row.recipient_id);
        }
        for (const task of (repairs || [])) {
          if (task.status !== 'done') {
            if (task.status === 'review' && spareParts) {
              await spareParts.confirmUsage(user, {repairId: task.id}, tx);
            }
            await releaseEvidence(user, tx, task.id);
            await tx.unsafe(`INSERT INTO ${model(user, 'resolveddefect')}(id) VALUES($1::uuid) ON CONFLICT DO NOTHING`, [task.id]);
            await detachPartUsages(user, tx, task.id);
            if (task.assignee_id) touched.add(task.assignee_id);
            if (task.assigned_by_id) touched.add(task.assigned_by_id);
            await tx.unsafe(`DELETE FROM ${model(user, 'defectrepair')} WHERE id=$1::uuid`, [task.id]);
          }
        }
      }

      if (hasNotif) {
        const rawLabel = String(deleted.label || '').trim();
        const label = rawLabel || 'Botón';
        const sameLabel = Boolean(rawLabel && remainingLabels.has(rawLabel.toLowerCase()));
        if (!sameLabel) {
          const removedDef = await deleteNotificationsSafe(
            tx, table, tenant(user),
            "kind='defect' AND maintenance_key IS NULL AND plan_name=$1 AND button_name=$2",
            [planName, label],
            {returning: 'recipient_id'},
          );
          for (const row of (removedDef || [])) if (row?.recipient_id) touched.add(row.recipient_id);
        } else if (Array.isArray(deleted.maintenance_defects) && deleted.maintenance_defects.length) {
          for (const entry of deleted.maintenance_defects) {
            const piece = String(entry?.key || '').trim();
            if (!piece) continue;
            const removedDef = await deleteNotificationsSafe(
              tx, table, tenant(user),
              "kind='defect' AND maintenance_key IS NULL AND plan_name=$1 AND button_name=$2 AND (title=$3 OR message LIKE $4)",
              [planName, label, piece.slice(0, 120), `%· ${piece} ·%`],
              {returning: 'recipient_id'},
            );
            for (const row of (removedDef || [])) if (row?.recipient_id) touched.add(row.recipient_id);
          }
        }
      }

      if (exclusiveKey) {
        if (hasSub) {
          const openSubs = await tx.unsafe(
            `SELECT id, status, submitted_by_id, button_name, drive_images
             FROM ${model(user, 'maintenancesubmission')}
             WHERE maintenance_key=$1::uuid AND status IN ('uploading','pending') FOR UPDATE`,
            [key],
          );
          for (const report of (openSubs || [])) {
            if (hasNotif) {
              const removedRev = await deleteNotificationsSafe(
                tx, table, tenant(user), 'review_report_id=$1', [report.id], {returning: 'recipient_id'},
              );
              for (const row of (removedRev || [])) if (row?.recipient_id) touched.add(row.recipient_id);
            }
            if (report.submitted_by_id) touched.add(report.submitted_by_id);
            const uploading = report.status === 'uploading';
            if (spareParts) {
              if (uploading) {
                await spareParts.restoreUsage(user, null, {
                  submissionId: report.id,
                  note: `Devolución de mantención: ${report.button_name || ''}`.trim(),
                }, tx);
              } else {
                await spareParts.confirmUsage(user, {submissionId: report.id}, tx);
              }
            }
            const hasImages = Array.isArray(report.drive_images) && report.drive_images.length > 0;
            if (hasImages) {
              await tx.unsafe(
                `UPDATE ${model(user, 'maintenancesubmission')}
                 SET status='cleanup', submitted_by_id=NULL, title='', description='', plan_name='', button_name='', responsible_name=''
                 WHERE id=$1`,
                [report.id],
              );
            } else {
              if (await hasTable(user, 'mobileApp_maintenancepartusage', tx)) {
                await tx.unsafe(
                  `UPDATE ${model(user, 'maintenancepartusage')} SET submission_id=NULL WHERE submission_id=$1`,
                  [report.id],
                );
              }
              await tx.unsafe(`DELETE FROM ${model(user, 'maintenancesubmission')} WHERE id=$1`, [report.id]);
            }
          }
        }
        if (hasNotif) {
          const removedRest = await deleteNotificationsSafe(
            tx, table, tenant(user), 'maintenance_key=$1::uuid', [key], {returning: 'recipient_id'},
          );
          for (const row of (removedRest || [])) if (row?.recipient_id) touched.add(row.recipient_id);
        }
        if (hasLatestTable) {
          await tx.unsafe(`DELETE FROM ${model(user, 'latestmaintenance')} WHERE maintenance_key=$1::uuid`, [key]);
        }
      }
    }

    if (touched.size && inbox?.touch) {
      await inbox.touch(user, [...touched], tx);
    }
  }

  async function syncButtonAlerts(user, tx, {planName, ownerUid, ownerUsername, scheduleChanges, latestMap}) {
    if (!scheduleChanges?.length || !inbox?.roles || !inbox?.touch || !inbox?.activeMembers) return;
    if (!(await hasTable(user, 'mobileApp_maintenancenotification', tx))) return;
    const [dayRow] = await tx.unsafe(`SELECT ${dates} AS today, ((${dates})::date + 2)::text AS limit_day`);
    const today = dayRow?.today;
    const limitDay = dayRow?.limit_day;
    if (!today || !limitDay) return;

    const activeChanges = scheduleChanges.filter(entry =>
      entry.prior || (entry.nextDue && entry.nextDue <= limitDay),
    );
    if (!activeChanges.length) return;

    const members = await inbox.activeMembers(user, tx);
    const notices = model(user, 'maintenancenotification');
    const withCreatedAt = await hasNotificationCreatedAt(user, tx);
    const hasSub = await hasTable(user, 'mobileApp_maintenancesubmission', tx);
    const touched = new Set();

    for (const entry of activeChanges) {
      const btnObj = {
        kind: 'pdf',
        imported_by_id: ownerUid,
        owner_username: ownerUsername,
        button_creator: entry.creator,
        maintenance_responsibles: entry.responsibles,
        maintenance_supervisors: entry.supervisors,
      };
      const {responsible, supervisors} = await inbox.roles(user, btnObj, tx, members);
      let oldResponsible = [], oldSupervisors = [];
      if (entry.prior) {
        const oldRoles = await inbox.roles(user, {
          ...btnObj,
          button_creator: entry.prior.creator,
          maintenance_responsibles: entry.prior.responsibles,
          maintenance_supervisors: entry.prior.supervisors,
        }, tx, members);
        oldResponsible = oldRoles.responsible;
        oldSupervisors = oldRoles.supervisors;
      }
      const responsibleIds = responsible.map(member => member.id);
      const removedObs = !entry.nextDue
        ? await deleteNotificationsSafe(
          tx, table, tenant(user),
          "maintenance_key=$1::uuid AND kind IN ('alert','reminder','retry') AND NOT button_deleted",
          [entry.maintenanceKey],
          {returning: 'recipient_id'},
        )
        : await deleteNotificationsSafe(
          tx, table, tenant(user),
          `maintenance_key=$1::uuid AND kind IN ('alert','reminder','retry') AND NOT button_deleted
           AND NOT (recipient_id = ANY($2::bigint[]) AND last_maintenance IS NOT DISTINCT FROM $3::date AND due_date IS NOT DISTINCT FROM $4::date)`,
          [entry.maintenanceKey, responsibleIds, entry.lastDate, entry.nextDue],
          {returning: 'recipient_id'},
        );
      for (const row of (removedObs || [])) if (row?.recipient_id) touched.add(row.recipient_id);

      if (entry.nextDue && entry.nextDue <= limitDay && responsible.length && latestMap.get(entry.maintenanceKey) !== today) {
        const kind = entry.nextDue < today ? 'alert' : 'reminder';
        for (const member of responsible) {
          const [retry] = await tx.unsafe(
            `SELECT 1 FROM ${notices} WHERE kind='retry' AND maintenance_key=$1::uuid
             AND recipient_id=$2 AND NOT button_deleted
             AND last_maintenance IS NOT DISTINCT FROM $3::date AND due_date IS NOT DISTINCT FROM $4::date LIMIT 1`,
            [entry.maintenanceKey, member.id, entry.lastDate, entry.nextDue],
          );
          if (retry) continue;
          const args = [
            entry.maintenanceKey, member.id, entry.lastDate, entry.nextDue, today,
            planName, entry.buttonName, entry.categoryName, displayName(member),
          ];
          let changed = [];
          if (kind === 'alert') {
            changed = await tx.unsafe(
              `UPDATE ${notices} SET last_maintenance=$3::date, due_date=$4::date, day=$5::date,
                 plan_name=$6, button_name=$7, category_name=$8, responsible_id=$2, responsible_name=$9,
                 push_state=CASE WHEN due_date IS DISTINCT FROM $4::date OR last_maintenance IS DISTINCT FROM $3::date THEN 'pending' ELSE push_state END
               WHERE kind='alert' AND maintenance_key=$1::uuid AND recipient_id=$2 AND NOT button_deleted
                 AND (day < $5::date OR due_date IS DISTINCT FROM $4::date OR last_maintenance IS DISTINCT FROM $3::date)
               RETURNING id`,
              args,
            );
          }
          if (!changed?.length) {
            await tx.unsafe(
              `INSERT INTO ${notices}
                 (maintenance_key, recipient_id, responsible_id, last_maintenance, due_date, day,
                  plan_name, button_name, category_name, responsible_name, kind, sender_name, message,
                  title, description, button_deleted, push_state${withCreatedAt ? ', created_at' : ''})
               VALUES ($1::uuid, $2, $2, $3::date, $4::date, $5::date, $6, $7, $8, $9, $10, '', '', '', '', false, 'pending'${withCreatedAt ? ', now()' : ''})
               ON CONFLICT DO NOTHING`,
              [...args, kind],
            );
          }
          touched.add(member.id);
        }
      }

      if (hasSub) {
        const [pendingReport] = await tx.unsafe(
          `SELECT id, maintenance_key::text AS maintenance_key, submitted_by_id, responsible_name,
                  last_maintenance::text AS last_maintenance, due_date::text AS due_date,
                  plan_name, button_name, to_char(created_at AT TIME ZONE 'America/Santiago','YYYY-MM-DD') AS day
           FROM ${model(user, 'maintenancesubmission')}
           WHERE maintenance_key=$1::uuid AND status='pending' LIMIT 1 FOR UPDATE`,
          [entry.maintenanceKey],
        );
        if (pendingReport) {
          const supIds = supervisors.map(member => member.id);
          const removedRev = await deleteNotificationsSafe(
            tx, table, tenant(user),
            'review_report_id=$1 AND NOT (recipient_id = ANY($2::bigint[]))',
            [pendingReport.id, supIds],
            {returning: 'recipient_id'},
          );
          for (const row of (removedRev || [])) if (row?.recipient_id) touched.add(row.recipient_id);
          for (const supervisor of supervisors) {
            await tx.unsafe(
              `INSERT INTO ${notices}
                 (kind, maintenance_key, recipient_id, review_report_id, responsible_id, responsible_name,
                  last_maintenance, due_date, plan_name, button_name, category_name, sender_name,
                  day, message, title, description, button_deleted, push_state${withCreatedAt ? ', created_at' : ''})
               VALUES ('review', $1::uuid, $2, $3, $4, $5, $6::date, $7::date, $8, $9, '', '', $10::date, $11, '', '', false, 'pending'${withCreatedAt ? ', now()' : ''})
               ON CONFLICT DO NOTHING`,
              [
                pendingReport.maintenance_key, supervisor.id, pendingReport.id,
                pendingReport.submitted_by_id, pendingReport.responsible_name || '',
                pendingReport.last_maintenance, pendingReport.due_date,
                pendingReport.plan_name || planName, pendingReport.button_name || entry.buttonName,
                pendingReport.day || today,
                `${pendingReport.button_name || entry.buttonName} · Plano ${pendingReport.plan_name || planName}. Revisa el reporte de ${pendingReport.responsible_name || ''} en tu buzón.`,
              ],
            );
            touched.add(supervisor.id);
          }
        }
      }

      if (await hasTables(user, tx) && inbox?.repairReviewers) {
        const reviewRepairs = await tx.unsafe(
          `SELECT id::text AS id, maintenance_key::text AS maintenance_key, assigned_by_id,
                  plan_name, button_name, assignee_name
           FROM ${model(user, 'defectrepair')}
           WHERE maintenance_key=$1::uuid AND status='review'`,
          [entry.maintenanceKey],
        );
        for (const task of (reviewRepairs || [])) {
          const reviewers = await inbox.repairReviewers(user, task, btnObj, tx, members);
          const reviewerIds = reviewers.map(member => member.id).filter(Boolean);
          const removedInspect = reviewerIds.length
            ? await deleteNotificationsSafe(
              tx, table, tenant(user),
              "repair_id=$1::uuid AND kind='inspect' AND NOT (recipient_id = ANY($2::bigint[]))",
              [task.id, reviewerIds],
              {returning: 'recipient_id'},
            )
            : await deleteNotificationsSafe(
              tx, table, tenant(user),
              "repair_id=$1::uuid AND kind='inspect'",
              [task.id],
              {returning: 'recipient_id'},
            );
          for (const row of (removedInspect || [])) if (row?.recipient_id) touched.add(row.recipient_id);
          const existingInspect = await tx.unsafe(
            `SELECT recipient_id FROM ${notices} WHERE repair_id=$1::uuid AND kind='inspect'`,
            [task.id],
          );
          const existingSet = new Set((existingInspect || []).map(row => String(row.recipient_id)));
          for (const reviewer of reviewers) {
            if (existingSet.has(String(reviewer.id))) continue;
            await tx.unsafe(
              `INSERT INTO ${notices}
                 (kind, repair_id, recipient_id, responsible_id, responsible_name, maintenance_key,
                  last_maintenance, due_date, day, plan_name, button_name, category_name, sender_name,
                  message, title, description, button_deleted, push_state${withCreatedAt ? ', created_at' : ''})
               VALUES ('inspect', $1::uuid, $2, NULL, '', $3::uuid, NULL, NULL, $4::date, $5, $6, '', $7, $8, '', '', false, 'pending'${withCreatedAt ? ', now()' : ''})
               ON CONFLICT DO NOTHING`,
              [
                task.id, reviewer.id, task.maintenance_key || entry.maintenanceKey, today,
                String(task.plan_name || planName).slice(0, 255),
                String(task.button_name || entry.buttonName || 'Botón').slice(0, 255),
                String(task.assignee_name || '').slice(0, 301),
                `Revisa el arreglo informado por ${task.assignee_name || ''}.`,
              ],
            );
            touched.add(reviewer.id);
          }
        }
      }

      for (const member of [...responsible, ...supervisors, ...oldResponsible, ...oldSupervisors]) {
        if (member?.id) touched.add(member.id);
      }
    }

    if (touched.size) {
      await inbox.touch(user, [...touched], tx);
    }
  }

  async function notifyDefects(user, tx, changes) {
    const pending = [];
    const removedDefects = [];
    for (const change of changes) {
      const previous = new Map(change.priorDefects.map(row => [row.key.toLowerCase(), row]));
      const after = new Map(change.afterDefects.map(row => [row.key.toLowerCase(), row]));
      const replacedIds = [];
      for (const [key, old] of previous.entries()) {
        if (old.repair_id && !sameDefect(old, after.get(key))) {
          replacedIds.push(old.repair_id);
        } else if (!after.has(key) && !old.repair_id) {
          removedDefects.push({change, old});
        }
      }
      if (replacedIds.length) {
        const active = await tx.unsafe(`SELECT 1 FROM ${model(user, 'defectrepair')}
          WHERE id = ANY($1::uuid[]) AND status <> 'done' LIMIT 1`, [replacedIds]);
        check(!active.length, 'El arreglo de este botón cambió. Vuelve a abrir el plano.', 409);
      }
      for (const row of change.afterDefects) {
        const old = previous.get(row.key.toLowerCase()) || {};
        const updated = row.key !== old.key || row.value !== old.value || row.urgency !== old.urgency;
        const primary = updated && row.urgency > 7;
        const assigning = Boolean(row.repair_id && row.repair_id !== old.repair_id);
        if (assigning) check(user.role === 'administrator', 'Solo los administradores pueden asignar arreglos.', 403);
        const selected = (assigning || updated || (row.recipient || '') !== (old.recipient || '')) ? (row.recipient || '') : '';
        if (primary || selected) {
          pending.push({change, row, primary, selected, assigning});
        }
      }
    }
    if (removedDefects.length) {
      const removedRecipients = new Set();
      for (const {change, old} of removedDefects) {
        const piece = String(old.key || '');
        const deleted = change.maintenanceKey
          ? await deleteNotificationsSafe(
            tx, table, tenant(user),
            "kind='defect' AND NOT button_deleted AND ((maintenance_key=$1::uuid AND title=$2) OR (plan_name=$3 AND button_name=$4 AND message LIKE $5))",
            [change.maintenanceKey, piece.slice(0, 120), change.planName, change.buttonName, `%· ${piece} ·%`],
            {returning: 'recipient_id'},
          )
          : await deleteNotificationsSafe(
            tx, table, tenant(user),
            "kind='defect' AND NOT button_deleted AND plan_name=$1 AND button_name=$2 AND message LIKE $3",
            [change.planName, change.buttonName, `%· ${piece} ·%`],
            {returning: 'recipient_id'},
          );
        for (const row of (deleted || [])) if (row?.recipient_id) removedRecipients.add(row.recipient_id);
      }
      if (removedRecipients.size) await inbox.touch(user, [...removedRecipients], tx);
    }
    if (!pending.length) return;

    const newIds = pending.filter(item => item.assigning).map(item => item.row.repair_id);
    if (newIds.length) {
      const [existingRepair] = await tx.unsafe(`SELECT 1 FROM ${model(user, 'defectrepair')} WHERE id = ANY($1::uuid[]) LIMIT 1`, [newIds]);
      const [existingResolved] = await tx.unsafe(`SELECT 1 FROM ${model(user, 'resolveddefect')} WHERE id = ANY($1::uuid[]) LIMIT 1`, [newIds]);
      check(!existingRepair && !existingResolved, 'La solicitud de arreglo ya cambió. Vuelve a abrir el plano.', 409);
    }

    const members = await directory(user, tx);
    const byRecipientKey = new Map(members.map(member => [recipientKeyFor(user.company_id, member), member]));
    const primaryMember = members.find(member => member.primary_administrator) || null;
    if (pending.some(item => item.primary)) {
      check(primaryMember, 'Se necesita un administrador principal activo para enviar la alerta de urgencia.');
    }
    for (const item of pending) {
      if (item.selected) {
        check(byRecipientKey.has(item.selected), 'El usuario elegido ya no está disponible. Selecciona otra cuenta para la alerta.');
      }
      if (item.assigning) {
        const target = byRecipientKey.get(item.selected);
        check(['worker', 'administrator'].includes(target.role), 'La cuenta seleccionada ya no puede realizar arreglos.');
      }
    }

    const [senderRow] = await tx.unsafe(`SELECT id FROM ${table(tenant(user), 'auth_user')} WHERE username=$1 AND is_active`, [user.username]);
    const senderId = senderRow?.id ?? null;
    const senderName = displayName(user);
    const touched = new Set();

    for (const {change, row, primary, selected, assigning} of pending) {
      const recipientKeys = [...new Set([selected, primary ? recipientKeyFor(user.company_id, primaryMember) : ''].filter(Boolean))].sort();
      const message = `Urgencia ${formatUrgency(row.urgency)}/10 · ${row.key} · ${change.buttonName}`;
      for (const key of recipientKeys) {
        const target = byRecipientKey.get(key);
        let repairId = null;
        if (assigning && key === selected) {
          check(change.maintenanceKey && uuid.test(change.maintenanceKey), 'El botón asignado necesita una referencia de mantención válida.');
          const assigneeName = displayName(target);
          await tx.unsafe(`INSERT INTO ${model(user, 'defectrepair')}
            (id, maintenance_key, plan_key, plan_name, button_name, piece, defect, assigned_by_id, assignee_id,
             assigner_name, assignee_name, status, attempt, performed_on, title, description,
             maintenance_title, maintenance_description, maintenance_result, repair_feedback, maintenance_feedback)
            VALUES ($1::uuid, $2::uuid, $3, $4, $5, $6, $7, $8, $9, $10, $11, 'open', 0, NULL, '', '', '', '', '', '', '')
            ON CONFLICT (id) DO NOTHING`,
            [row.repair_id, change.maintenanceKey, change.planKey, change.planName, change.buttonName, row.key, row.value,
             senderId, target.id, senderName, assigneeName]);
          repairId = row.repair_id;
        }
        const withCreatedAt = await hasNotificationCreatedAt(user, tx);
        await tx.unsafe(`INSERT INTO ${model(user, 'maintenancenotification')}
          (kind, repair_id, recipient_id, responsible_id, responsible_name, maintenance_key, last_maintenance, due_date, day,
           plan_name, button_name, category_name, sender_name, message, title, description, button_deleted, push_state${withCreatedAt ? ', created_at' : ''})
          VALUES ($1, $2::uuid, $3, NULL, '', $4::uuid, NULL, NULL, (${dates})::date, $5, $6, '', $7, $8, $9, $10, false, 'pending'${withCreatedAt ? ', now()' : ''})`,
          [repairId ? 'repair' : 'defect', repairId, target.id, change.maintenanceKey || null,
           change.planName, change.buttonName, senderName, message,
           repairId ? '' : String(row.key || '').slice(0, 120), row.value]);
        touched.add(target.id);
      }
    }
    await inbox.touch(user, [...touched], tx);
  }

  async function todaySantiago(tx) {
    const [row] = await query(tx, `SELECT ${dates} AS today`);
    return row.today;
  }

  function cleanTextField(value, limit) {
    const text = typeof value === 'string' ? value.trim() : '';
    check(text.length > 0, 'Completa el título y la descripción de cada trabajo informado.');
    check(text.length <= limit, `El campo supera el máximo de ${limit} caracteres.`);
    return text;
  }

  async function repairOperation(user, opId, tx) {
    check(uuid.test(opId), 'La referencia del informe no es válida.');
    const [row] = await query(tx, `SELECT * FROM app_mobile.operations
      WHERE id=$1::uuid AND company_id=$2::uuid AND principal_id=$3 ${tx ? 'FOR UPDATE' : ''}`,
      [opId, user.company_id, user.principal_id]);
    return row;
  }

  async function reserve(user, uid, repairId, value) {
    check(uuid.test(repairId), 'La solicitud de arreglo no es válida.');
    check(uuid.test(value.operation_id), 'La referencia del informe no es válida.');
    check(await hasTables(user), 'Esta empresa aún no tiene habilitados los reportes de arreglo.', 503);

    const existing = await repairOperation(user, value.operation_id);
    if (existing) {
      check(existing.kind === 'repair_report' && existing.entity === 'repair:' + repairId, 'La operación corresponde a otro arreglo.', 409);
      return {committed: existing.state === 'committed', operation_id: existing.id};
    }

    const title = cleanTextField(value.title, 120);
    const description = cleanTextField(value.description, 2000);
    const today = await todaySantiago();
    const performedOn = value.performed_on || today;
    check(/^\d{4}-\d{2}-\d{2}$/.test(performedOn) && !Number.isNaN(Date.parse(performedOn + 'T00:00:00Z')), 'Indica una fecha válida para el arreglo.');
    check(performedOn <= today, 'La fecha del arreglo no puede ser futura.');

    const fullMaintenance = Boolean(value.full_maintenance);
    let maintenanceTitle = '', maintenanceDescription = '';
    if (fullMaintenance) {
      maintenanceTitle = cleanTextField(value.maintenance_title, 120);
      maintenanceDescription = cleanTextField(value.maintenance_description, 2000);
    }

    const photos = Array.isArray(value.photos) ? value.photos : [];
    check(photos.length <= 4 && photos.every(p => p && typeof p === 'object' && typeof p.maintenance === 'boolean'),
      'La lista de imágenes no es válida.');
    const repairPhotoCount = photos.filter(p => !p.maintenance).length;
    const maintenancePhotoCount = photos.filter(p => p.maintenance).length;
    check(repairPhotoCount <= 1, 'Adjunta hasta una imagen del arreglo.');
    check(fullMaintenance ? maintenancePhotoCount <= 3 : maintenancePhotoCount === 0, 'Puedes adjuntar hasta 3 imágenes de mantención.');

    const usedParts = spareParts ? spareParts.parseUsedParts(value.used_parts) : [];
    if (usedParts.length && spareParts) {
      await spareParts.validateAvailability(user, usedParts);
    }

    const [task] = await q(`SELECT * FROM ${model(user, 'defectrepair')} WHERE id=$1::uuid AND assignee_id=$2`, [repairId, uid]);
    check(task, 'La solicitud de arreglo no existe.', 404);
    check(task.status === 'open' && String(task.attempt) === String(value.attempt),
      'Esta solicitud cambió. Revisa la versión actual en tu buzón.', 409);
    if (fullMaintenance) {
      check(task.maintenance_result !== 'accepted', 'La mantención de esta solicitud ya fue aprobada.', 400);
    }

    let ids = [];
    if (photos.length) {
      const response = await drive(user, '/files/generateIds?space=drive&count=' + photos.length);
      check(response.ok, 'No se pudieron reservar las fotografías.', 503);
      ids = (await response.json()).ids;
      check(Array.isArray(ids) && ids.length === photos.length && ids.every(id => driveId.test(id)),
        'Drive no confirmó las fotografías.', 503);
    }

    const payload = {
      repair_id: repairId, attempt: task.attempt, title, description, performed_on: performedOn,
      full_maintenance: fullMaintenance, maintenance_title: maintenanceTitle, maintenance_description: maintenanceDescription,
      photos: photos.map((photo, index) => ({id: ids[index], maintenance: photo.maintenance})),
      ...(usedParts.length ? {used_parts: usedParts} : {}),
    };
    const entity = 'repair:' + repairId;
    await q(`UPDATE app_mobile.operations SET state='conflict'
      WHERE company_id=$1::uuid AND entity=$2 AND kind='repair_report'
        AND state IN ('reserved','uploaded')
        AND (principal_id=$3 OR expires_at < now())`,
      [user.company_id, entity, user.principal_id]);
    try {
      await q(`INSERT INTO app_mobile.operations(id, company_id, principal_id, entity, kind, base_revision, payload)
        VALUES($1::uuid, $2::uuid, $3, $4, 'repair_report', $5, $6::jsonb)`,
        [value.operation_id, user.company_id, user.principal_id, entity, String(task.attempt), db.json(payload)]);
    } catch (error) {
      if (error.code === '23505') {
        const retry = await repairOperation(user, value.operation_id);
        if (retry) return {committed: retry.state === 'committed', operation_id: retry.id};
        throw new PublicError('Este arreglo tiene otro envío en curso. Se reintentará automáticamente.', 423);
      }
      throw error;
    }
    return {committed: false, operation_id: value.operation_id};
  }

  async function upload(user, opId, index, request) {
    const op = await repairOperation(user, opId);
    check(op && op.kind === 'repair_report', 'El informe ya no está disponible.', 404);
    if (op.state === 'committed') return {saved: true};
    const spec = op.payload?.photos?.[index - 1];
    check(spec && driveId.test(spec.id), 'La foto no corresponde al informe.', 404);
    const contentType = String(request.headers.get('content-type') || '').toLowerCase();
    check(contentType.startsWith('image/jpeg'), 'La foto debe enviarse en formato JPEG.');
    const rawLength = request.headers.get('content-length');
    const hasLength = rawLength !== null && String(rawLength).trim() !== '';
    const declaredLength = hasLength ? Number(rawLength) : NaN;
    if (hasLength) {
      check(Number.isFinite(declaredLength) && declaredLength > 3 && declaredLength <= photoLimit,
        'La foto supera el límite o no es JPEG.');
    }
    const photo = new Uint8Array(await request.arrayBuffer());
    check(photo.length > 3 && photo.length <= photoLimit, 'La foto supera el límite permitido.');
    if (hasLength) {
      check(photo.length === declaredLength, 'La imagen se recibió incompleta.');
    }
    check(photo[0] === 255 && photo[1] === 216, 'La imagen no es válida.');
    const {folders} = await credentials(user);
    const metadata = {id: spec.id, name: 'mantencion-temporal-' + crypto.randomUUID() + '.jpg', mimeType: 'image/jpeg'};
    if (folders.originals) metadata.parents = [folders.originals];
    const boundary = crypto.randomUUID();
    const body = new Blob([
      `--${boundary}\r\nContent-Type: application/json\r\n\r\n${JSON.stringify(metadata)}\r\n--${boundary}\r\nContent-Type: image/jpeg\r\n\r\n`,
      photo, `\r\n--${boundary}--\r\n`,
    ]);
    const response = await drive(user, 'https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id', {
      method: 'POST', headers: {'Content-Type': 'multipart/related; boundary=' + boundary}, body,
    });
    let verified = response.ok && (await response.json()).id === spec.id;
    if (response.status === 409) {
      const existing = await drive(user, '/files/' + spec.id + '?fields=size,mimeType,trashed');
      if (existing.ok) {
        const item = await existing.json();
        verified = !item.trashed && Number(item.size) === photo.length && item.mimeType === 'image/jpeg';
      }
    }
    check(verified, 'Drive no confirmó la imagen.', 503);
    return {saved: true};
  }

  async function confirm(user, uid, opId) {
    const first = await repairOperation(user, opId);
    check(first && first.kind === 'repair_report', 'El informe ya no está disponible.', 404);
    if (first.state === 'committed') return {committed: true};
    for (const photo of first.payload.photos || []) {
      const result = await drive(user, '/files/' + photo.id + '?fields=id,trashed');
      check(result.ok && !(await result.json()).trashed, 'Falta confirmar una fotografía.', 503);
    }
    return db.begin(async tx => {
      const op = await repairOperation(user, opId, tx);
      if (op.state === 'committed') return {committed: true};
      const payload = op.payload;
      const [task] = await tx.unsafe(`SELECT * FROM ${model(user, 'defectrepair')}
        WHERE id=$1::uuid AND assignee_id=$2 FOR UPDATE`, [payload.repair_id, uid]);
      check(task, 'La solicitud de arreglo no existe.', 404);
      check(task.status === 'open' && task.attempt === payload.attempt,
        'Esta solicitud cambió. Revisa la versión actual en tu buzón.', 409);
      const current = await inbox.button(user, task.maintenance_key, tx);
      const reviewers = inbox.repairReviewers
        ? await inbox.repairReviewers(user, task, current, tx)
        : (task.assigned_by_id ? [{id: task.assigned_by_id}] : []);
      check(reviewers.length > 0, 'No hay un administrador supervisor disponible para revisar este arreglo.', 409);

      const maintenanceResult = payload.full_maintenance ? 'pending' : task.maintenance_result;
      const mTitle = payload.full_maintenance ? payload.maintenance_title : task.maintenance_title;
      const mDesc = payload.full_maintenance ? payload.maintenance_description : task.maintenance_description;
      await tx.unsafe(`UPDATE ${model(user, 'defectrepair')}
        SET title=$2, description=$3, maintenance_title=$4, maintenance_description=$5, maintenance_result=$6,
            attempt=attempt+1, performed_on=$7::date, status='review'
        WHERE id=$1::uuid`,
        [task.id, payload.title, payload.description, mTitle, mDesc, maintenanceResult, payload.performed_on]);

      if (Array.isArray(payload.used_parts) && payload.used_parts.length && spareParts) {
        await spareParts.applyUsage(user, uid, payload.used_parts, {
          repairId: task.id,
          maintenanceKey: task.maintenance_key,
          note: `Arreglo ${task.piece}: ${task.button_name}`,
        }, tx);
      }

      for (const photo of payload.photos || []) {
        await tx.unsafe(`INSERT INTO ${model(user, 'repairevidence')}(repair_id, maintenance, drive_id, cleanup_after)
          VALUES($1::uuid, $2, $3, now() + interval '30 days')
          ON CONFLICT (drive_id) DO UPDATE SET repair_id=EXCLUDED.repair_id`,
          [task.id, !!photo.maintenance, photo.id]);
      }

      const today = await todaySantiago(tx);
      const noticesTable = model(user, 'maintenancenotification');
      const withCreatedAt = await hasNotificationCreatedAt(user, tx);
      await deleteNotificationsSafe(tx, table, tenant(user), "repair_id=$1::uuid AND kind='inspect'", [task.id]);
      for (const reviewer of reviewers) {
        await tx.unsafe(`INSERT INTO ${noticesTable}
          (kind, repair_id, recipient_id, responsible_id, responsible_name, maintenance_key, last_maintenance, due_date, day,
           plan_name, button_name, category_name, sender_name, message, title, description, button_deleted, push_state${withCreatedAt ? ', created_at' : ''})
          VALUES ('inspect', $1::uuid, $2, $3, $4, $5::uuid, NULL, NULL, $6::date, $7, $8, '', '', $9, '', '', false, 'pending'${withCreatedAt ? ', now()' : ''})`,
          [task.id, reviewer.id, task.assignee_id, String(task.assignee_name || '').slice(0, 301),
           task.maintenance_key || null, today, task.plan_name, task.button_name,
           `${task.assignee_name} solicita validar el arreglo de ${task.piece}.`]);
      }

      const updated = await tx.unsafe(`UPDATE ${noticesTable}
        SET day=$2::date, message=$3, push_state='pending'${withCreatedAt ? ', created_at=now()' : ''}
        WHERE repair_id=$1::uuid AND kind='repair'`,
        [task.id, today, `Arreglo de ${task.piece} enviado a revisión.`]);
      void updated;

      await inbox.touch(user, [task.assignee_id, task.assigned_by_id, ...reviewers.map(r => r.id)].filter(Boolean), tx);
      await tx.unsafe("UPDATE app_mobile.operations SET state='committed' WHERE id=$1::uuid", [op.id]);
      return {committed: true};
    });
  }

  async function detachDefect(user, tx, task, resolved) {
    const cols = await markerColumns(user, tx);
    if (cols.has('maintenance_defects')) {
      for (const tbl of ['pdfmarker', 'motor']) {
        const exists = await hasTable(user, 'mobileApp_' + tbl, tx);
        if (!exists) continue;
        const rows = await tx.unsafe(`SELECT id, maintenance_defects FROM ${model(user, tbl)}
          WHERE maintenance_key=$1::uuid FOR UPDATE`, [task.maintenance_key]);
        for (const row of rows) {
          const filtered = [];
          let changed = false;
          for (const entry of row.maintenance_defects || []) {
            if (entry?.repair_id !== String(task.id)) filtered.push(entry);
            else {
              changed = true;
              if (!resolved) {
                const {repair_id: _drop, ...rest} = entry;
                filtered.push(rest);
              }
            }
          }
          if (changed) {
            await tx.unsafe(`UPDATE ${model(user, tbl)} SET maintenance_defects=$2::jsonb WHERE id=$1`,
              [row.id, db.json(filtered)]);
          }
        }
      }
    }

    const [proj] = await tx.unsafe(`SELECT manifest FROM app_mobile.projects
      WHERE company_id=$1::uuid AND project_key=$2 AND deleted_at IS NULL FOR UPDATE`,
      [user.company_id, task.plan_key]);
    if (proj && Array.isArray(proj.manifest?.markers)) {
      let changed = false;
      for (const marker of proj.manifest.markers) {
        if (!Array.isArray(marker.maintenance_defects)) continue;
        const filtered = [];
        for (const entry of marker.maintenance_defects) {
          if (entry?.repair_id !== String(task.id)) filtered.push(entry);
          else {
            changed = true;
            if (!resolved) {
              const {repair_id: _drop, ...rest} = entry;
              filtered.push(rest);
            }
          }
        }
        marker.maintenance_defects = filtered;
      }
      if (changed) {
        await tx.unsafe(`UPDATE app_mobile.projects SET manifest=$3::jsonb
          WHERE company_id=$1::uuid AND project_key=$2`, [user.company_id, task.plan_key, db.json(proj.manifest)]);
      }
    }

    if (resolved) {
      await tx.unsafe(`INSERT INTO ${model(user, 'resolveddefect')}(id) VALUES($1::uuid) ON CONFLICT DO NOTHING`, [task.id]);
    }
  }

  async function releaseEvidence(user, tx, repairId) {
    const photos = await tx.unsafe(`UPDATE ${model(user, 'repairevidence')}
      SET repair_id=NULL, cleanup_after=now() WHERE repair_id=$1::uuid RETURNING id, drive_id`, [repairId]);
    return photos;
  }

  async function detachPartUsages(user, tx, repairId) {
    if (await hasTable(user, 'mobileApp_maintenancepartusage', tx)) {
      await tx.unsafe(`UPDATE ${model(user, 'maintenancepartusage')}
        SET repair_id=NULL WHERE repair_id=$1::uuid`, [repairId]);
    }
  }

  async function cleanupEvidenceDrive(user, photos) {
    for (const photo of photos) {
      if (!driveId.test(photo.drive_id)) continue;
      try {
        const res = await drive(user, '/files/' + photo.drive_id, {method: 'DELETE'});
        if (res.ok || res.status === 404) {
          await q(`DELETE FROM ${model(user, 'repairevidence')} WHERE id=$1 AND repair_id IS NULL`, [photo.id]);
        }
      } catch (_) {
        // Keep the expired row so scheduled cleanup can retry later.
      }
    }
  }

  async function review(user, uid, repairId, value) {
    check(user.role === 'administrator', 'No tienes permiso para revisar este arreglo.', 403);
    check(uuid.test(repairId), 'La solicitud de arreglo no es válida.');
    check(await hasTables(user), 'Esta empresa aún no tiene habilitados los arreglos.', 503);

    const repairDecision = value.repair_decision;
    check(['accept', 'reject'].includes(repairDecision), 'Elige aprobar o rechazar cada trabajo informado.');
    const fixed = repairDecision === 'accept';
    let repairFeedback = '';
    if (!fixed) {
      const raw = typeof value.repair_feedback === 'string' ? value.repair_feedback.trim() : '';
      check(raw.length <= 2000, 'El campo supera el máximo de 2000 caracteres.');
      repairFeedback = raw;
    }

    const photos = await db.begin(async tx => {
      const [task] = await tx.unsafe(`SELECT *, performed_on::text AS performed_day FROM ${model(user, 'defectrepair')}
        WHERE id=$1::uuid FOR UPDATE`, [repairId]);
      check(task, 'La solicitud de arreglo no existe.', 404);
      const button = await inbox.button(user, task.maintenance_key, tx);
      const reviewers = inbox.repairReviewers
        ? await inbox.repairReviewers(user, task, button, tx)
        : (task.assigned_by_id ? [{id: task.assigned_by_id}] : []);
      check(reviewers.some(r => String(r.id) === String(uid)), 'La solicitud de arreglo no existe.', 404);
      check(task.status === 'review' && String(task.attempt) === String(value.attempt),
        'Esta solicitud cambió. Revisa la versión actual en tu buzón.', 409);

      if (spareParts) {
        await spareParts.confirmUsage(user, {repairId: task.id}, tx);
      }
      const confirmedParts = spareParts ? await spareParts.appliedUsageForRepair(user, task.id, tx) : [];

      let maintenanceResult = task.maintenance_result;
      let maintenanceFeedback = task.maintenance_feedback;
      if (task.maintenance_result === 'pending') {
        const mDecision = value.maintenance_decision;
        check(['accept', 'reject'].includes(mDecision), 'Elige aprobar o rechazar cada trabajo informado.');
        const maintained = mDecision === 'accept';
        maintenanceFeedback = '';
        if (!maintained) {
          const raw = typeof value.maintenance_feedback === 'string' ? value.maintenance_feedback.trim() : '';
          check(raw.length <= 2000, 'El campo supera el máximo de 2000 caracteres.');
          maintenanceFeedback = raw;
        } else {
          const current = button;
          check(current, 'El botón ya no está disponible para confirmar su mantención.', 400);
          const [newerRow] = await tx.unsafe(`SELECT 1 FROM ${model(user, 'latestmaintenance')}
            WHERE maintenance_key=$1::uuid AND performed_on > $2::date`, [task.maintenance_key, task.performed_day]);
          const newer = (current.last_day && current.last_day > task.performed_day) || Boolean(newerRow);
          if (!newer) {
            const assigned = await inbox.roles(user, current, tx);
            const affected = new Set([
              ...assigned.responsible.map(m => String(m.id)),
              ...assigned.supervisors.map(m => String(m.id)),
              ...reviewers.map(m => String(m.id)),
              ...[task.assignee_id, task.assigned_by_id].filter(Boolean).map(String),
            ]);
            const nextDue = current.maintenance_interval
              ? nextDate(task.performed_day, current.maintenance_interval, current.maintenance_unit)
              : null;
            if (spareParts && await spareParts.hasUsedPartsColumn(user, tx)) {
              await tx.unsafe(`INSERT INTO ${model(user, 'latestmaintenance')}(maintenance_key, title, description, performed_on, used_parts)
                VALUES ($1::uuid, $2, $3, $4::date, $5::jsonb)
                ON CONFLICT (maintenance_key) DO UPDATE
                SET title=EXCLUDED.title, description=EXCLUDED.description, performed_on=EXCLUDED.performed_on, used_parts=EXCLUDED.used_parts`,
                [task.maintenance_key, task.maintenance_title, task.maintenance_description, task.performed_day, db.json(confirmedParts)]);
            } else {
              await tx.unsafe(`INSERT INTO ${model(user, 'latestmaintenance')}(maintenance_key, title, description, performed_on)
                VALUES ($1::uuid, $2, $3, $4::date)
                ON CONFLICT (maintenance_key) DO UPDATE
                SET title=EXCLUDED.title, description=EXCLUDED.description, performed_on=EXCLUDED.performed_on`,
                [task.maintenance_key, task.maintenance_title, task.maintenance_description, task.performed_day]);
            }
            if (nextDue) {
              await tx.unsafe(`UPDATE ${model(user, current.marker)} SET last_maintenance=$2::date, next_maintenance=$3::date WHERE id=$1`,
                [current.id, task.performed_day, nextDue]);
            }
            const notices = model(user, 'maintenancenotification');
            await deleteNotificationsSafe(tx, table, tenant(user), "maintenance_key=$1::uuid AND NOT button_deleted AND kind IN ('alert','reminder','retry')", [task.maintenance_key]);
            const today = await todaySantiago(tx);
            const withCreatedAt = await hasNotificationCreatedAt(user, tx);
            for (const recipient of [...affected].sort()) {
              const msg = String(recipient) === String(task.assignee_id)
                ? `Tu mantención fue aceptada con éxito. ${task.button_name} · Plano ${current.plan_name}.`
                : '';
              const updated = await tx.unsafe(`UPDATE ${notices}
                SET responsible_id=$3, responsible_name=$4, last_maintenance=$5::date, due_date=$6::date,
                    day=$7::date, plan_name=$8, button_name=$9, button_deleted=false, message=$10, push_state='pending'${withCreatedAt ? ', created_at=now()' : ''}
                WHERE kind='confirmed' AND maintenance_key=$1::uuid AND recipient_id=$2 RETURNING id`,
                [task.maintenance_key, recipient, task.assignee_id, task.assignee_name, task.performed_day, nextDue,
                 today, current.plan_name, task.button_name, msg]);
              if (!updated.length) {
                await tx.unsafe(`INSERT INTO ${notices}
                  (kind, recipient_id, responsible_id, responsible_name, maintenance_key, last_maintenance, due_date, day,
                   plan_name, button_name, category_name, sender_name, message, title, description, button_deleted, push_state${withCreatedAt ? ', created_at' : ''})
                  VALUES ('confirmed', $1, $2, $3, $4::uuid, $5::date, $6::date, $7::date, $8, $9, '', '', $10, '', '', false, 'pending'${withCreatedAt ? ', now()' : ''})
                  ON CONFLICT DO NOTHING`,
                  [recipient, task.assignee_id, task.assignee_name, task.maintenance_key, task.performed_day, nextDue,
                   today, current.plan_name, task.button_name, msg]);
              }
            }
            await inbox.touch(user, [...affected], tx);
          }
        }
        maintenanceResult = maintained ? 'accepted' : 'rejected';
      }

      const nextStatus = fixed ? 'done' : 'open';
      if (fixed) {
        await detachDefect(user, tx, task, true);
      }
      await tx.unsafe(`UPDATE ${model(user, 'defectrepair')}
        SET status=$2, repair_feedback=$3, maintenance_feedback=$4, maintenance_result=$5 WHERE id=$1::uuid`,
        [task.id, nextStatus, repairFeedback, maintenanceFeedback, maintenanceResult]);

      const released = await releaseEvidence(user, tx, task.id);
      const notices = model(user, 'maintenancenotification');
      const inspectRows = await tx.unsafe(`SELECT recipient_id FROM ${notices} WHERE repair_id=$1::uuid AND kind='inspect'`, [task.id]);
      await deleteNotificationsSafe(tx, table, tenant(user), "repair_id=$1::uuid AND kind='inspect'", [task.id]);
      const today = await todaySantiago(tx);
      const reviewer = reviewers.find(r => String(r.id) === String(uid));
      const reviewerName = reviewer ? displayName(reviewer) : (user.first_name || user.last_name ? displayName(user) : task.assigner_name);
      const affectedIds = [
        task.assignee_id,
        task.assigned_by_id,
        ...reviewers.map(r => r.id),
        ...inspectRows.map(r => r.recipient_id),
      ].filter(Boolean);
      if (fixed) {
        await deleteNotificationsSafe(tx, table, tenant(user), "repair_id=$1::uuid AND kind='repair'", [task.id]);
        const defectRows = task.maintenance_key
          ? await deleteNotificationsSafe(tx, table, tenant(user), "kind='defect' AND NOT button_deleted AND ((maintenance_key=$1::uuid AND title=$2) OR (plan_name=$3 AND button_name=$4 AND message LIKE $5))", [task.maintenance_key, String(task.piece || '').slice(0, 120), task.plan_name, task.button_name, `%· ${task.piece} ·%`], { returning: 'recipient_id' })
          : await deleteNotificationsSafe(tx, table, tenant(user), "kind='defect' AND NOT button_deleted AND plan_name=$1 AND button_name=$2 AND message LIKE $3", [task.plan_name, task.button_name, `%· ${task.piece} ·%`], { returning: 'recipient_id' });
        if (task.assignee_id) {
          const withCreatedAt = await hasNotificationCreatedAt(user, tx);
          await tx.unsafe(`INSERT INTO ${notices}
            (kind, recipient_id, responsible_id, responsible_name, maintenance_key, last_maintenance, due_date, day,
             plan_name, button_name, category_name, sender_name, message, title, description, button_deleted, push_state${withCreatedAt ? ', created_at' : ''})
            VALUES ('general', $1, NULL, '', $2::uuid, NULL, NULL, $3::date, $4, $5, '', $6, $7, 'Arreglo confirmado', '', false, 'pending'${withCreatedAt ? ', now()' : ''})`,
            [task.assignee_id, task.maintenance_key || null, today, task.plan_name || '', task.button_name || '',
             reviewerName, `Arreglo de ${task.piece} confirmado por ${reviewerName}.`]);
        }
        affectedIds.push(...defectRows.map(r => r.recipient_id).filter(Boolean));
      } else {
        const createdAtSql = await hasNotificationCreatedAt(user, tx) ? ', created_at=now()' : '';
        await tx.unsafe(`UPDATE ${notices} SET day=$2::date, message=$3, push_state='pending'${createdAtSql}
          WHERE repair_id=$1::uuid AND kind='repair'`,
          [task.id, today, `Arreglo de ${task.piece} rechazado por ${reviewerName}.`]);
      }
      await inbox.touch(user, affectedIds, tx);
      return released;
    });

    await cleanupEvidenceDrive(user, photos);
    return {saved: true};
  }

  async function decline(user, uid, repairId) {
    check(user.role === 'administrator', 'No tienes permiso para declinar este arreglo.', 403);
    check(uuid.test(repairId), 'La solicitud de arreglo no es válida.');
    check(await hasTables(user), 'Esta empresa aún no tiene habilitados los arreglos.', 503);

    const photos = await db.begin(async tx => {
      const [task] = await tx.unsafe(`SELECT * FROM ${model(user, 'defectrepair')}
        WHERE id=$1::uuid AND assignee_id=$2 AND assigned_by_id IS DISTINCT FROM $2 AND status <> 'done' FOR UPDATE`,
        [repairId, uid]);
      check(task, 'La solicitud de arreglo no existe.', 404);
      if (task.assigned_by_id && !user.primary_administrator) {
        const [assignerRow] = await tx.unsafe(
          `SELECT (coalesce(p.is_primary_administrator, false) OR u.username='company_owner') AS primary
           FROM ${table(tenant(user), 'auth_user')} u
           LEFT JOIN ${model(user, 'userprofile')} p ON p.user_id=u.id
           WHERE u.id=$1 LIMIT 1`,
          [task.assigned_by_id],
        );
        check(!assignerRow?.primary, 'No puedes eliminar una solicitud de arreglo asignada por el administrador principal.', 403);
      }
      if (spareParts) {
        await spareParts.restoreUsage(user, uid, {repairId: task.id, note: `Arreglo declinado: ${task.piece}`}, tx);
      }
      await detachDefect(user, tx, task, false);
      const released = await releaseEvidence(user, tx, task.id);
      const notices = model(user, 'maintenancenotification');
      const inspectRows = await tx.unsafe(`SELECT recipient_id FROM ${notices} WHERE repair_id=$1::uuid AND kind='inspect'`, [task.id]);
      await deleteNotificationsSafe(tx, table, tenant(user), 'repair_id=$1::uuid', [task.id]);
      if (task.assigned_by_id) {
        const today = await todaySantiago(tx);
        const withCreatedAt = await hasNotificationCreatedAt(user, tx);
        await tx.unsafe(`INSERT INTO ${notices}
          (kind, recipient_id, responsible_id, responsible_name, maintenance_key, last_maintenance, due_date, day,
           plan_name, button_name, category_name, sender_name, message, title, description, button_deleted, push_state${withCreatedAt ? ', created_at' : ''})
          VALUES ('general', $1, NULL, '', $2::uuid, NULL, NULL, $3::date, $4, $5, '', $6, $7, 'Solicitud de arreglo eliminada', '', false, 'pending'${withCreatedAt ? ', now()' : ''})`,
          [task.assigned_by_id, task.maintenance_key || null, today, task.plan_name || '', task.button_name || '',
           task.assignee_name, `${task.assignee_name} declinó el arreglo de ${task.piece} en ${task.button_name} del plano ${task.plan_name}.`]);
      }
      await inbox.touch(user, [task.assignee_id, task.assigned_by_id, ...inspectRows.map(r => r.recipient_id)].filter(Boolean), tx);
      await detachPartUsages(user, tx, task.id);
      await tx.unsafe(`DELETE FROM ${model(user, 'defectrepair')} WHERE id=$1::uuid`, [task.id]);
      return released;
    });
    await cleanupEvidenceDrive(user, photos);
    return {saved: true};
  }

  async function evidence(user, uid, photoId) {
    check(/^\d+$/.test(String(photoId)) && await hasTables(user), 'La evidencia ya no está disponible.', 404);
    const [photo] = await q(`SELECT e.drive_id, r.assignee_id, r.assigned_by_id, r.maintenance_key::text AS maintenance_key
      FROM ${model(user, 'repairevidence')} e JOIN ${model(user, 'defectrepair')} r ON r.id=e.repair_id
      WHERE e.id=$1 AND r.status='review'`, [Number(photoId)]);
    let allowed = Boolean(photo && String(photo.assignee_id) === String(uid));
    if (photo && !allowed && user.role === 'administrator') {
      if (inbox.repairReviewers) {
        const reviewers = await inbox.repairReviewers(user, photo);
        allowed = reviewers.some(r => String(r.id) === String(uid));
      } else {
        allowed = String(photo.assigned_by_id) === String(uid);
      }
    }
    check(allowed, 'La evidencia ya no está disponible.', 404);
    check(driveId.test(photo.drive_id), 'La evidencia ya no está disponible.', 404);
    const response = await drive(user, '/files/' + photo.drive_id + '?alt=media');
    check(response.ok && response.headers.get('content-type')?.startsWith('image/jpeg'),
      'No se pudo recuperar la fotografía.', 503);
    return new Response(response.body, {
      headers: {'Content-Type': 'image/jpeg', 'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'},
    });
  }

  async function history(user, uid) {
    if (!await hasTables(user)) return {items: []};
    const rows = await q(`SELECT id::text AS pk, maintenance_key::text AS maintenance_key, plan_key, plan_name, button_name,
        piece, defect, assigner_name, assignee_name, assignee_id, title, description, performed_on::text AS performed_on
      FROM ${model(user, 'defectrepair')} WHERE status='done' ORDER BY performed_on DESC NULLS LAST, id ASC LIMIT 300`);
    const partsByRepair = new Map();
    if (spareParts && rows.length && await spareParts.hasTables(user)) {
      const partRows = await q(`SELECT repair_id::text AS repair_id, part_name, part_code, quantity, category_name, is_mandatory
        FROM ${model(user, 'maintenancepartusage')}
        WHERE repair_id = ANY($1::uuid[]) AND status='applied' ORDER BY id`, [rows.map(r => r.pk)]);
      for (const part of partRows) {
        const list = partsByRepair.get(part.repair_id) || [];
        list.push({
          name: part.part_name,
          code: part.part_code || '',
          quantity: Number(part.quantity),
          category_name: part.category_name || '',
          is_mandatory: Boolean(part.is_mandatory),
        });
        partsByRepair.set(part.repair_id, list);
      }
    }
    const formatHistory = items => items.map(({assignee_id: _a, ...rest}) => ({
      ...rest,
      used_parts: partsByRepair.get(rest.pk) || [],
    }));
    if (user.role === 'administrator') {
      return {items: formatHistory(rows)};
    }
    const roles = await q(`SELECT r.id, r.all_plans, r.can_view FROM ${model(user, 'planrole')} r
      WHERE r.id IN (
        SELECT planrole_id FROM ${model(user, 'planrole_users')} WHERE user_id=$1
        UNION SELECT g.planrole_id FROM ${model(user, 'planrolegroup_roles')} g
        JOIN ${model(user, 'planrolegroup_users')} u ON u.planrolegroup_id=g.planrolegroup_id WHERE u.user_id=$1
      )`, [uid]);
    const restricted = roles.length > 0 && !roles.some(r => r.can_view && r.all_plans);
    if (!restricted) {
      return {items: formatHistory(rows)};
    }
    const visibleKeys = new Set();
    const hasCadPlan = await hasTable(user, 'mobileApp_plan');
    const hasCadRoleLinks = hasCadPlan && await hasTable(user, 'mobileApp_planrole_cad_plans');
    for (const role of roles.filter(r => r.can_view)) {
      const pdfRows = await q(`SELECT p.cloud_key FROM ${model(user, 'pdfplan')} p
        JOIN ${model(user, 'planrole_pdf_plans')} l ON l.pdfplan_id=p.id WHERE l.planrole_id=$1 AND p.draft_of_id IS NULL`, [role.id]);
      for (const r of pdfRows) visibleKeys.add(r.cloud_key);
      if (hasCadRoleLinks) {
        const cadRows = await q(`SELECT p.cloud_key FROM ${model(user, 'plan')} p
          JOIN ${model(user, 'planrole_cad_plans')} l ON l.plan_id=p.id WHERE l.planrole_id=$1 AND p.draft_of_id IS NULL`, [role.id]);
        for (const r of cadRows) visibleKeys.add(r.cloud_key);
      }
    }
    const ownSql = hasCadPlan
      ? `SELECT cloud_key FROM ${model(user, 'pdfplan')} WHERE draft_of_id IS NULL AND (owner_username=$1 OR (imported_by_id=$2 AND owner_username=''))
         UNION SELECT cloud_key FROM ${model(user, 'plan')} WHERE draft_of_id IS NULL AND (owner_username=$1 OR (imported_by_id=$2 AND owner_username=''))`
      : `SELECT cloud_key FROM ${model(user, 'pdfplan')} WHERE draft_of_id IS NULL AND (owner_username=$1 OR (imported_by_id=$2 AND owner_username=''))`;
    const ownRows = await q(ownSql, [user.username, uid]);
    for (const r of ownRows) visibleKeys.add(r.cloud_key);

    return {
      items: formatHistory(rows.filter(row => String(row.assignee_id) === String(uid) || visibleKeys.has(row.plan_key))),
    };
  }

  async function deleteHistory(user, _uid, repairId, value) {
    check(user.role === 'administrator', 'No tienes permiso para eliminar del historial.', 403);
    check(uuid.test(repairId), 'El registro no es válido.');
    check(value?.confirm === 'yes', 'Confirma la eliminación permanente.', 400);
    check(await hasTables(user), 'Esta empresa aún no tiene historial de desperfectos.', 503);

    const photos = await db.begin(async tx => {
      const [task] = await tx.unsafe(`SELECT * FROM ${model(user, 'defectrepair')}
        WHERE id=$1::uuid AND status='done' FOR UPDATE`, [repairId]);
      check(task, 'El registro de historial no existe.', 404);
      const released = await releaseEvidence(user, tx, task.id);
      await detachPartUsages(user, tx, task.id);
      await deleteNotificationsSafe(tx, table, tenant(user), 'repair_id=$1::uuid', [task.id]);
      await inbox.touch(user, [task.assignee_id, task.assigned_by_id].filter(Boolean), tx);
      await tx.unsafe(`DELETE FROM ${model(user, 'defectrepair')} WHERE id=$1::uuid AND status='done'`, [task.id]);
      return released;
    });
    await cleanupEvidenceDrive(user, photos);
    return {deleted: true};
  }

  return {
    hasTables, projectState, syncPublishedProject,
    reserve, upload, confirm, review, decline, evidence, history, deleteHistory,
  };
}
