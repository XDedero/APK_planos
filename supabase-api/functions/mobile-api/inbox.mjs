import {deleteNotificationsSafe} from './tenant_cleanup.mjs';

const dates = "to_char(now() AT TIME ZONE 'America/Santiago','YYYY-MM-DD')";
const actions = ['alert', 'reminder', 'retry'];
const operationId = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const driveId = /^[A-Za-z0-9_-]{8,128}$/;
const photoLimit = 5 * 1024 * 1024;
const parseImageIds = raw => {
  if (Array.isArray(raw)) return raw;
  if (typeof raw === 'string') {
    try {
      const parsed = JSON.parse(raw);
      if (Array.isArray(parsed)) return parsed;
    } catch (_) { /* ignore malformed legacy string */ }
  }
  return [];
};

const repairSchemaCache = new Set();

export function createInbox({db, q, table, tenant, userId, drive, credentials, requireValue: check, spareParts = null, ensureCompanyOwner = null}) {
  const model = (user, name) => table(tenant(user), 'mobileApp_' + name);
  const query = (tx, text, args = []) => tx ? tx.unsafe(text, args) : q(text, args);
  const displayName = user => [user.first_name, user.last_name].filter(Boolean).join(' ') || user.username;

  const schemaTablesCache = new Set();

  async function hasTable(user, tableName, tx) {
    const schema = tenant(user);
    const key = `${schema}:${tableName}`;
    if (schemaTablesCache.has(key)) return true;
    const rows = await query(tx, `SELECT 1 FROM information_schema.tables
      WHERE table_schema=$1 AND table_name=$2`, [schema, tableName]);
    if (rows.length) schemaTablesCache.add(key);
    return rows.length > 0;
  }

  async function hasRepairTables(user, tx) {
    const schema = tenant(user);
    if (repairSchemaCache.has(schema)) return true;
    const rows = await query(tx, `SELECT 1 FROM information_schema.tables
      WHERE table_schema=$1 AND table_name='mobileApp_defectrepair'`, [schema]);
    if (rows.length) repairSchemaCache.add(schema);
    return rows.length > 0;
  }

  async function button(user, key, tx) {
    const models = [['pdf', 'pdfmarker', 'pdfplan']];
    if (await hasTable(user, 'mobileApp_motor', tx) && await hasTable(user, 'mobileApp_plan', tx)) {
      models.push(['dxf', 'motor', 'plan']);
    }
    for (const [kind, marker, plan] of models) {
      const rows = await query(tx, `SELECT b.*, b.last_maintenance::text AS last_day, b.next_maintenance::text AS due_day,
            p.name AS plan_name, p.imported_by_id, p.owner_username, p.id AS plan_pk, c.name AS category_name
        FROM ${model(user, marker)} b JOIN ${model(user, plan)} p ON p.id=b.plan_id
        LEFT JOIN ${model(user, 'buttoncategory')} c ON c.id=b.category_id
        WHERE b.maintenance_key=$1::uuid AND p.draft_of_id IS NULL
        ORDER BY b.id DESC LIMIT 1 ${tx ? 'FOR UPDATE OF b' : ''}`, [key]);
      if (rows.length) return {...rows[0], kind, marker};
    }
    return null;
  }

  async function buttonByName(user, planName, buttonLabel, tx) {
    if (!planName || !buttonLabel) return null;
    const models = [['pdf', 'pdfmarker', 'pdfplan', 'label']];
    if (await hasTable(user, 'mobileApp_motor', tx) && await hasTable(user, 'mobileApp_plan', tx)) {
      models.push(['dxf', 'motor', 'plan', 'name']);
    }
    for (const [kind, marker, plan, col] of models) {
      const rows = await query(tx, `SELECT b.*, b.last_maintenance::text AS last_day, b.next_maintenance::text AS due_day,
            p.name AS plan_name, p.imported_by_id, p.owner_username, p.id AS plan_pk, c.name AS category_name
        FROM ${model(user, marker)} b JOIN ${model(user, plan)} p ON p.id=b.plan_id
        LEFT JOIN ${model(user, 'buttoncategory')} c ON c.id=b.category_id
        WHERE p.draft_of_id IS NULL AND p.name=$1 AND b.${col}=$2
        ORDER BY b.id DESC LIMIT 1 ${tx ? 'FOR UPDATE OF b' : ''}`, [planName, buttonLabel]);
      if (rows.length) return {...rows[0], kind, marker};
    }
    return null;
  }

  const isPrimaryMember = member => Boolean(member && (member.primary || member.primary_administrator || member.username === 'company_owner'));

  async function activeMembers(user, tx) {
    if (ensureCompanyOwner) await ensureCompanyOwner(user, tx);
    return query(tx, `SELECT u.id,u.username,u.first_name,u.last_name,
        coalesce(p.role,CASE WHEN u.is_superuser OR u.is_staff THEN 'administrator' ELSE 'viewer' END) role,
        (coalesce(p.is_primary_administrator,false) OR u.username='company_owner') primary
        FROM ${table(tenant(user), 'auth_user')} u LEFT JOIN ${model(user, 'userprofile')} p ON p.user_id=u.id
        WHERE u.is_active ORDER BY (coalesce(p.is_primary_administrator,false) OR u.username='company_owner') DESC,u.id`);
  }

  function resolveSupervisorsList(requested, admins) {
    const byName = new Map(admins.map(member => [member.username, member]));
    const primary = admins.find(member => isPrimaryMember(member)) || null;
    const collect = names => {
      const chosen = [], seen = new Set();
      for (const username of names) {
        const account = byName.get(username);
        if (account && !seen.has(String(account.id))) {
          seen.add(String(account.id));
          chosen.push(account);
        }
      }
      return chosen;
    };
    if (primary) {
      if (!Array.isArray(requested)) return [primary];
      const chosen = collect(requested);
      if (chosen.some(account => String(account.id) === String(primary.id))) {
        return chosen.slice(0, 2);
      }
      const extra = chosen.find(account => String(account.id) !== String(primary.id));
      return extra ? [primary, extra] : [primary];
    }
    if (!Array.isArray(requested)) return admins.slice(0, 1);
    return collect(requested).slice(0, 2);
  }

  async function roles(user, current, tx, cachedMembers = null) {
    const members = cachedMembers || await activeMembers(user, tx);
    const admins = members.filter(member => member.role === 'administrator');
    const allowed = current.maintenance_responsibles ?? [current.button_creator];
    const responsible = [];
    for (const member of members) {
      if (!allowed.includes(member.username) || isPrimaryMember(member) || !['worker','administrator'].includes(member.role)) continue;
      if (member.role === 'worker' && !(await mayView(user, member.id, current, tx))) continue;
      responsible.push(member);
    }
    return {responsible, supervisors: resolveSupervisorsList(current.maintenance_supervisors, admins)};
  }

  async function repairReviewers(user, task, current = null, tx = null, cachedMembers = null) {
    if (!task) return [];
    current ??= task.maintenance_key ? await button(user, task.maintenance_key, tx) : null;
    const members = cachedMembers || await activeMembers(user, tx);
    const admins = members.filter(member => member.role === 'administrator');
    const byId = new Map(admins.map(member => [String(member.id), member]));
    const primary = admins.find(member => isPrimaryMember(member)) || null;
    const assigner = task.assigned_by_id ? (byId.get(String(task.assigned_by_id)) || null) : null;
    const buttonSupervisors = current ? resolveSupervisorsList(current.maintenance_supervisors, admins) : [];
    if (primary) {
      const reviewers = [primary];
      let second = buttonSupervisors.find(account => String(account.id) !== String(primary.id)) || null;
      if (!second && assigner && String(assigner.id) !== String(primary.id)) second = assigner;
      if (second) reviewers.push(second);
      return reviewers.slice(0, 2);
    }
    if (current && Array.isArray(current.maintenance_supervisors)) {
      const seen = new Set(), reviewers = [];
      for (const account of [...buttonSupervisors, assigner]) {
        if (account && !seen.has(String(account.id))) {
          seen.add(String(account.id));
          reviewers.push(account);
          if (reviewers.length >= 2) break;
        }
      }
      return reviewers;
    }
    return assigner ? [assigner] : buttonSupervisors.slice(0, 2);
  }

  async function mayView(user, uid, current, tx) {
    if (String(current.imported_by_id) === String(uid)) return true;
    const roles = await query(tx, `SELECT r.id,r.all_plans,r.can_view FROM ${model(user, 'planrole')} r
      WHERE r.id IN (
        SELECT planrole_id FROM ${model(user, 'planrole_users')} WHERE user_id=$1
        UNION SELECT g.planrole_id FROM ${model(user, 'planrolegroup_roles')} g
        JOIN ${model(user, 'planrolegroup_users')} u ON u.planrolegroup_id=g.planrolegroup_id WHERE u.user_id=$1
      )`, [uid]);
    if (!roles.length || roles.some(role => role.can_view && role.all_plans)) return true;
    const link = current.kind === 'pdf' ? 'pdf_plans' : 'cad_plans';
    if (current.kind !== 'pdf' && !(await hasTable(user, 'mobileApp_planrole_cad_plans', tx))) return false;
    const column = current.kind === 'pdf' ? 'pdfplan' : 'plan';
    for (const role of roles.filter(role => role.can_view)) {
      if ((await query(tx, `SELECT 1 FROM ${model(user, 'planrole_' + link)}
          WHERE planrole_id=$1 AND ${column}_id=$2`, [role.id, current.plan_pk])).length) return true;
    }
    return false;
  }

  async function touch(user, ids, tx) {
    for (const uid of new Set(ids.filter(Boolean).map(String))) {
      await query(tx, `INSERT INTO ${model(user,'maintenanceinboxstate')}(user_id,revision) VALUES ($1,$2)
        ON CONFLICT(user_id) DO UPDATE SET revision=EXCLUDED.revision`, [uid, crypto.randomUUID()]);
    }
  }

  const createdAtCache = new Map();
  async function hasCreatedAtColumn(user, tx) {
    const schema = tenant(user);
    if (!createdAtCache.has(schema)) {
      const rows = await query(tx, "SELECT 1 FROM information_schema.columns WHERE table_schema=$1 AND table_name='mobileApp_maintenancenotification' AND column_name='created_at'", [schema]);
      createdAtCache.set(schema, Boolean(rows?.length));
    }
    return createdAtCache.get(schema);
  }

  async function cleanupAbandonedUploading(user, {maintenanceKey = null, uid = null} = {}, tx = null) {
    const submissions = model(user, 'maintenancesubmission');
    const selectSql = maintenanceKey
      ? (uid != null
        ? `SELECT id FROM ${submissions} WHERE maintenance_key=$1::uuid AND status='uploading' AND (submitted_by_id=$2 OR created_at < now() - interval '10 minutes') ${tx ? 'FOR UPDATE' : ''}`
        : `SELECT id FROM ${submissions} WHERE maintenance_key=$1::uuid AND status='uploading' AND created_at < now() - interval '10 minutes' ${tx ? 'FOR UPDATE' : ''}`)
      : `SELECT id FROM ${submissions} WHERE status='uploading' AND created_at < now() - interval '10 minutes' ${tx ? 'FOR UPDATE' : ''}`;
    const selectArgs = maintenanceKey ? (uid != null ? [maintenanceKey, uid] : [maintenanceKey]) : [];
    const stale = await query(tx, selectSql, selectArgs);
    if (!stale?.length) return 0;
    const hasPartUsage = await hasTable(user, 'mobileApp_maintenancepartusage', tx);
    for (const row of stale) {
      if (spareParts) {
        await spareParts.restoreUsage(user, uid || null, {
          submissionId: row.id,
          note: 'Devolución por envío incompleto de mantención',
        }, tx);
      }
      if (hasPartUsage) {
        await query(tx, `UPDATE ${model(user, 'maintenancepartusage')} SET submission_id=NULL WHERE submission_id=$1`, [row.id]);
      }
      await deleteNotificationsSafe(tx, table, tenant(user), 'review_report_id=$1', [row.id]);
      await query(tx, `DELETE FROM ${submissions} WHERE id=$1 AND status='uploading'`, [row.id]);
      await query(tx, 'DELETE FROM app_mobile.report_requests WHERE company_id=$1::uuid AND report_id=$2', [user.company_id, row.id]);
    }
    return stale.length;
  }

  async function pruneExpired(user, uid) {
    const staleUploading = await q(
      `SELECT id FROM ${model(user, 'maintenancesubmission')} WHERE status='uploading' AND created_at < now() - interval '10 minutes' LIMIT 1`,
    );
    if (staleUploading?.length) {
      const runHeal = async tx => cleanupAbandonedUploading(user, {uid: null}, tx);
      if (db?.begin) await db.begin(runHeal);
      else await runHeal({unsafe: q});
    }
    const notices = model(user, 'maintenancenotification');
    const createdAt = await hasCreatedAtColumn(user);
    const repairTables = await hasRepairTables(user);
    const exemptParts = [
      "n.kind IN ('alert','retry','defect')",
      `(n.kind='review' AND EXISTS (SELECT 1 FROM ${model(user,'maintenancesubmission')} s WHERE s.id=n.review_report_id AND s.status IN ('uploading','pending')))`,
    ];
    if (repairTables) {
      exemptParts.push(`(n.kind IN ('repair','inspect') AND EXISTS (SELECT 1 FROM ${model(user,'defectrepair')} r WHERE r.id=n.repair_id AND r.status IN ('open','review')))`);
    }
    const whereClause = createdAt
      ? `(n.kind='update' OR (n.created_at <= now() - interval '24 hours' AND NOT (NOT n.button_deleted AND (${exemptParts.join(' OR ')}))))`
      : `n.kind='update'`;
    const params = uid ? [uid] : [];
    const recipientClause = uid ? ' AND n.recipient_id=$1' : '';
    const candidate = await q(`SELECT n.id FROM ${notices} n WHERE ${whereClause}${recipientClause} LIMIT 1`, params);
    if (!candidate?.length) return;
    const runDelete = async (tx) => deleteNotificationsSafe(
      tx,
      table,
      tenant(user),
      `${whereClause}${recipientClause}`,
      params,
      { alias: 'n', returning: 'n.recipient_id' },
    );
    const removed = db?.begin ? await db.begin(runDelete) : await runDelete({ unsafe: q });
    if (removed?.length) {
      await touch(user, removed.map(r => r.recipient_id));
    }
  }

  const MAINTENANCE_CHECK_TTL_MS = 60_000;
  const lastMaintenanceCheck = new Map();

  async function revision(user, uid, {ensureAlerts = true, forceCheck = false} = {}) {
    const checkKey = `${tenant(user)}:${uid}`;
    const now = Date.now();
    const entry = lastMaintenanceCheck.get(checkKey) || { prune: 0, alerts: 0 };
    const shouldPrune = forceCheck || (now - entry.prune >= MAINTENANCE_CHECK_TTL_MS);
    const shouldCheckAlerts = ensureAlerts && (forceCheck || (now - entry.alerts >= MAINTENANCE_CHECK_TTL_MS));
    if (shouldPrune || shouldCheckAlerts) {
      if (lastMaintenanceCheck.size > 2000 && !lastMaintenanceCheck.has(checkKey)) {
        const oldestKey = lastMaintenanceCheck.keys().next().value;
        if (oldestKey !== undefined) lastMaintenanceCheck.delete(oldestKey);
      }
      if (shouldPrune) {
        entry.prune = now;
        await pruneExpired(user, uid);
      }
      if (shouldCheckAlerts) {
        entry.alerts = now;
        await ensureOwnAlerts(user, uid);
      }
      lastMaintenanceCheck.set(checkKey, entry);
    }
    const withCreatedAt = await hasCreatedAtColumn(user);
    const hasRepairs = await hasRepairTables(user);
    const pendingSql = ['administrator', 'worker'].includes(user.role)
      ? `coalesce((SELECT string_agg(sub.id::text, ',') FROM (SELECT id FROM ${model(user,'maintenancesubmission')} WHERE status='pending' ORDER BY id LIMIT 100) sub), '')`
      : "''";
    const repairSql = hasRepairs
      ? `coalesce((SELECT count(DISTINCT r.id)::text || ':' || coalesce(max(r.attempt)::text,'') || ':' || count(DISTINCT r.id) FILTER (WHERE r.status='open')::text || ':' || count(DISTINCT r.id) FILTER (WHERE r.status='review')::text || ':' || count(DISTINCT r.id) FILTER (WHERE r.status='done')::text FROM ${model(user,'defectrepair')} r LEFT JOIN ${model(user,'maintenancenotification')} rn ON rn.repair_id=r.id WHERE r.assignee_id=$1 OR rn.recipient_id=$1), '')`
      : "''";
    const [row] = await q(`SELECT ${dates} AS day,
       coalesce((SELECT revision::text FROM ${model(user,'maintenanceinboxstate')} WHERE user_id=$1),'') AS revision,
       coalesce(stats.total, 0) AS total,
       coalesce(stats.latest_id::text, '') AS latest_id,
       coalesce(${withCreatedAt ? 'stats.latest_at::text' : "''"}, '') AS latest_at,
       ${pendingSql} AS pending_sig,
       ${repairSql} AS repair_sig
       FROM (
         SELECT count(*)::int AS total, max(n.id) AS latest_id${withCreatedAt ? ', max(n.created_at) AS latest_at' : ''}
         FROM ${model(user,'maintenancenotification')} n
         WHERE n.recipient_id=$1 AND n.kind <> 'update'
           AND (n.button_deleted OR n.kind NOT IN ('alert','reminder','retry') OR n.responsible_id=$1)
       ) stats`, [uid]);
    return [
      user.company_id, uid, user.role,
      String(row.total ?? 0), String(row.latest_id ?? ''), String(row.latest_at ?? ''), String(row.pending_sig ?? ''),
      String(row.repair_sig ?? ''), row.day, row.revision,
    ].join(':');
  }

  async function snapshot(user, uid) {
    const initial = await revision(user, uid, {forceCheck: true});
    const withCreatedAt = await hasCreatedAtColumn(user);
    const rows = await q(`SELECT n.*, n.id AS pk, n.day::text AS day, n.due_date::text AS due_date,
      n.last_maintenance::text AS last_maintenance, l.title AS latest_title, l.description AS latest_description,
      l.performed_on::text AS latest_date, coalesce(to_jsonb(l)->'used_parts', '[]'::jsonb) AS latest_used_parts,
      ${withCreatedAt ? "coalesce(to_char(n.created_at, 'YYYYMMDDHH24MISSUS'), '')" : "''"} AS created_at_key
      FROM ${model(user,'maintenancenotification')} n
      LEFT JOIN ${model(user,'latestmaintenance')} l ON l.maintenance_key=n.maintenance_key
      WHERE n.recipient_id=$1 AND n.kind <> 'update' AND (n.button_deleted OR n.kind NOT IN ('alert','reminder','retry') OR n.responsible_id=$1)
      ORDER BY n.day DESC,n.id DESC LIMIT 250`, [uid]);
    const repairIds = [...new Set(rows.map(row => row.repair_id).filter(Boolean))];
    const repairMap = new Map();
    const buttonCache = new Map();
    const getButton = async key => {
      if (!key) return null;
      const cacheKey = String(key);
      if (!buttonCache.has(cacheKey)) {
        buttonCache.set(cacheKey, await button(user, cacheKey));
      }
      return buttonCache.get(cacheKey);
    };
    let cachedMembers = null;
    const getMembers = async () => {
      cachedMembers ??= await activeMembers(user);
      return cachedMembers;
    };
    if (repairIds.length && await hasRepairTables(user)) {
      const [repairs, photos, repairPartsMap] = await Promise.all([
        q(`SELECT id::text AS pk, id::text AS id, maintenance_key::text AS maintenance_key, plan_key, plan_name,
             button_name, piece, defect, assigner_name, assignee_name, status, attempt,
             performed_on::text AS performed_on, title, description, maintenance_title, maintenance_description,
             maintenance_result, repair_feedback, maintenance_feedback, assigned_by_id, assignee_id
           FROM ${model(user,'defectrepair')} WHERE id = ANY($1::uuid[])`, [repairIds]),
        q(`SELECT id AS pk, repair_id::text AS repair_id, maintenance FROM ${model(user,'repairevidence')}
           WHERE repair_id = ANY($1::uuid[]) ORDER BY id`, [repairIds]),
        spareParts ? spareParts.reservedUsageForRepairs(user, repairIds) : Promise.resolve(new Map()),
      ]);
      const evidenceByRepair = new Map();
      for (const photo of photos) {
        const list = evidenceByRepair.get(photo.repair_id) || [];
        list.push({pk: photo.pk, maintenance: photo.maintenance});
        evidenceByRepair.set(photo.repair_id, list);
      }
      const memberById = (repairs.length && user.role === 'administrator')
        ? new Map((await getMembers()).map(member => [String(member.id), member]))
        : new Map();
      for (const repair of repairs) {
        const {assigned_by_id, assignee_id, ...fields} = repair;
        const assignedByMe = String(assigned_by_id) === String(uid);
        const assigner = assigned_by_id != null ? memberById.get(String(assigned_by_id)) : null;
        const assignedByPrimary = Boolean(assigner && (assigner.primary || assigner.primary_administrator));
        const isAssignee = assignee_id != null ? String(assignee_id) === String(uid) : true;
        const canDeclineMe = Boolean(
          user.role === 'administrator' && repair.status !== 'done'
          && isAssignee && !assignedByMe && (!assignedByPrimary || user.primary_administrator),
        );
        let canReviewMe = assignedByMe && user.role === 'administrator';
        if (user.role === 'administrator' && repair.status === 'review' && repair.maintenance_key) {
          const currentBtn = await getButton(repair.maintenance_key);
          const reviewers = await repairReviewers(user, repair, currentBtn, null, await getMembers());
          canReviewMe = reviewers.some(member => String(member.id) === String(uid));
        }
        repairMap.set(repair.id, {
          ...fields,
          assigned_by_me: assignedByMe,
          can_review_me: canReviewMe,
          can_decline_me: canDeclineMe,
          evidence: evidenceByRepair.get(repair.id) || [],
          active_parts: repairPartsMap.get(String(repair.id)) || [],
        });
      }
    }
    const reviewReportIds = user.role === 'administrator'
      ? [...new Set(rows.filter(row => row.kind === 'review' && row.review_report_id).map(row => row.review_report_id))]
      : [];
    const submissionPartsMap = spareParts && reviewReportIds.length
      ? await spareParts.reservedUsageForSubmissions(user, reviewReportIds)
      : new Map();
    const rolesCache = new Map();
    const getRoles = async currentBtn => {
      if (!currentBtn) return {responsible: [], supervisors: []};
      const cacheKey = `${currentBtn.kind}:${currentBtn.id}`;
      if (!rolesCache.has(cacheKey)) {
        rolesCache.set(cacheKey, await roles(user, currentBtn, null, await getMembers()));
      }
      return rolesCache.get(cacheKey);
    };
    const awaitingCache = new Map();
    const isAwaitingReview = async key => {
      const cacheKey = String(key);
      if (!awaitingCache.has(cacheKey)) {
        const open = await q(`SELECT 1 FROM ${model(user,'maintenancesubmission')}
          WHERE maintenance_key=$1 AND status='pending'`, [key]);
        awaitingCache.set(cacheKey, open.length > 0);
      }
      return awaitingCache.get(cacheKey);
    };
    const items = [], reviews = [], events = [];
    const seenReviewIds = new Set();
    for (const row of rows) {
      const {latest_date, latest_title, latest_description, latest_used_parts, created_at_key, push_state: _push, ...item} = row;
      let repairTask = null;
      let reviewReportPk = null;
      if (row.kind === 'review') {
        if (user.role !== 'administrator') continue;
        if (seenReviewIds.has(String(row.review_report_id))) continue;
        const [report] = await q(`SELECT id AS pk, maintenance_key, title,description,plan_name,button_name,responsible_name,
          created_at, CASE WHEN jsonb_typeof(drive_images) = 'array' THEN jsonb_array_length(drive_images) ELSE 0 END AS photos FROM ${model(user,'maintenancesubmission')}
          WHERE id=$1 AND status='pending'`, [row.review_report_id]);
        const currentBtn = report ? await getButton(report.maintenance_key) : null;
        if (!report || !(await accessToReview(user, uid, report, null, currentBtn, await getMembers(), getRoles))) continue;
        seenReviewIds.add(String(report.pk));
        reviewReportPk = report.pk;
        reviews.push({
          ...report,
          drive_images: Array.from({length: report.photos}, () => true),
          active_parts: submissionPartsMap.get(String(report.pk)) || [],
        });
      } else {
        if (row.repair_id) {
          repairTask = repairMap.get(String(row.repair_id)) || null;
          item.repair = repairTask;
          item.can_decline_repair = Boolean(row.kind === 'repair' && repairTask?.can_decline_me);
          item.can_dismiss = repairTask ? repairTask.status === 'done' : (row.button_deleted || !actions.includes(row.kind));
          item.dismissible = Boolean(item.can_dismiss);
          if (repairTask?.maintenance_key && repairTask.status === 'open') {
            const currentBtn = await getButton(repairTask.maintenance_key);
            item.button_category_id = currentBtn?.category_id ? String(currentBtn.category_id) : '';
            item.button_category_name = currentBtn?.category_name || '';
          }
        } else {
          if (row.kind === 'defect' && !row.button_deleted) {
            if (user.role === 'administrator') {
              if (user.primary_administrator) {
                item.can_confirm_defect = true;
              } else if (row.maintenance_key) {
                const currentBtn = await getButton(row.maintenance_key);
                if (currentBtn) {
                  const assigned = await getRoles(currentBtn);
                  item.can_confirm_defect = assigned.supervisors.some(member => String(member.id) === String(uid));
                } else {
                  item.can_confirm_defect = true;
                }
              } else {
                item.can_confirm_defect = true;
              }
            } else {
              item.can_confirm_defect = false;
            }
            item.dismissible = !item.can_confirm_defect;
            item.can_dismiss = item.dismissible;
          } else {
            item.can_dismiss = row.button_deleted || !actions.includes(row.kind);
            item.dismissible = Boolean(item.can_dismiss);
          }
          if (row.kind === 'confirmed' && latest_date) {
            item.latest = {
              title: latest_title,
              description: latest_description,
              performed_on: latest_date,
              used_parts: Array.isArray(latest_used_parts) ? latest_used_parts : [],
            };
          }
          if (!row.button_deleted && actions.includes(row.kind) && String(row.responsible_id) === String(uid)) {
            const current = await getButton(row.maintenance_key);
            item.button_category_id = current?.category_id ? String(current.category_id) : '';
            item.button_category_name = current?.category_name || row.category_name || '';
            if (matches(current, {last_day: row.last_maintenance, due_day: row.due_date})) {
              const assigned = await getRoles(current);
              if (assigned.responsible.some(member => String(member.id) === String(uid))) {
                item.can_submit = assigned.supervisors.length > 0;
                item.needs_supervisor = !item.can_submit;
                item.awaiting_review = await isAwaitingReview(row.maintenance_key);
              }
            }
          }
        }
        item.is_responsible = row.responsible_id != null && String(row.responsible_id) === String(uid);
        items.push(item);
      }
      const eventParts = [row.id, row.kind, row.day, row.last_maintenance, row.due_date];
      if (row.kind === 'confirmed' && created_at_key) eventParts.push(created_at_key);
      if (repairTask) eventParts.push(repairTask.status, repairTask.attempt);
      if (row.kind === 'review' && reviewReportPk != null) {
        events.push({id: eventParts.join(':'), kind: row.kind, report_pk: reviewReportPk});
      } else {
        events.push({id: eventParts.join(':'), kind: row.kind});
      }
    }
    if (user.role === 'administrator') {
      const directPending = await q(`SELECT id AS pk, maintenance_key, title, description, plan_name, button_name, responsible_name,
          created_at, last_maintenance::text AS last_day, due_date::text AS due_day,
          CASE WHEN jsonb_typeof(drive_images) = 'array' THEN jsonb_array_length(drive_images) ELSE 0 END AS photos
        FROM ${model(user,'maintenancesubmission')}
        WHERE status='pending'
        ORDER BY created_at ASC, id ASC LIMIT 100`);
      const missing = (directPending || []).filter(report => report && report.pk != null && !seenReviewIds.has(String(report.pk)));
      if (missing.length) {
        const missingPartsMap = spareParts
          ? await spareParts.reservedUsageForSubmissions(user, missing.map(report => report.pk))
          : new Map();
        for (const report of missing) {
          const currentBtn = await getButton(report.maintenance_key);
          if (!(await accessToReview(user, uid, report, null, currentBtn, await getMembers(), getRoles))) continue;
          seenReviewIds.add(String(report.pk));
          reviews.push({
            pk: report.pk,
            maintenance_key: report.maintenance_key,
            title: report.title,
            description: report.description,
            plan_name: report.plan_name,
            button_name: report.button_name,
            responsible_name: report.responsible_name,
            created_at: report.created_at,
            photos: report.photos,
            drive_images: Array.from({length: report.photos || 0}, () => true),
            active_parts: missingPartsMap.get(String(report.pk)) || [],
          });
          events.push({
            id: ['review-sub', report.pk, report.last_day || '', report.due_day || ''].join(':'),
            kind: 'review',
            report_pk: report.pk,
          });
        }
      }
    }
    return {revision: initial, items, reviews, events};
  }

  async function ensureOwnAlerts(user, uid) {
    if (!['administrator','worker'].includes(user.role) || user.primary_administrator) return;
    const models = [['pdfmarker','pdfplan','label']];
    if (await hasTable(user, 'mobileApp_motor') && await hasTable(user, 'mobileApp_plan')) {
      models.push(['motor','plan','name']);
    }
    for (const [marker, plan, label] of models) {
      const rows = await q(`SELECT DISTINCT ON (b.maintenance_key) b.maintenance_key, b.${label} AS button_name,
          p.name AS plan_name, b.last_maintenance::text AS last_maintenance,b.next_maintenance::text AS due_date,
          (${dates}) AS day, b.next_maintenance < (${dates})::date AS overdue, coalesce(c.name,'') AS category_name
        FROM ${model(user,marker)} b JOIN ${model(user,plan)} p ON p.id=b.plan_id
        LEFT JOIN ${model(user,'buttoncategory')} c ON c.id=b.category_id
        WHERE b.maintenance_key IS NOT NULL AND p.draft_of_id IS NULL AND b.next_maintenance <= (${dates})::date+2
        AND (b.maintenance_responsibles ? $1 OR (b.maintenance_responsibles IS NULL AND b.button_creator=$1))
        AND NOT EXISTS (SELECT 1 FROM ${model(user,'latestmaintenance')} l
          WHERE l.maintenance_key=b.maintenance_key AND l.performed_on=(${dates})::date)
        ORDER BY b.maintenance_key,b.id DESC LIMIT 250`,[user.username]);
      const keys = [...new Set(rows.map(r => String(r.maintenance_key)).filter(Boolean))];
      const existingByKey = new Map();
      if (keys.length) {
        const currentNotices = await q(`SELECT maintenance_key::text AS maintenance_key, kind, day::text AS day,
            last_maintenance::text AS last_maintenance, due_date::text AS due_date
          FROM ${model(user,'maintenancenotification')}
          WHERE recipient_id=$1 AND NOT button_deleted AND maintenance_key = ANY($2::uuid[])
            AND kind IN ('alert','reminder','retry')`, [uid, keys]);
        for (const notice of currentNotices) {
          const k = String(notice.maintenance_key);
          const list = existingByKey.get(k) || [];
          list.push(notice);
          existingByKey.set(k, list);
        }
      }
      const needsSync = rows.filter(row => {
        const notices = existingByKey.get(String(row.maintenance_key));
        if (!notices?.length) return true;
        const sameDates = n => (n.last_maintenance ?? null) === (row.last_maintenance ?? null) &&
          (n.due_date ?? null) === (row.due_date ?? null);
        if (notices.some(n => n.kind === 'retry' && sameDates(n))) return false;
        if (row.overdue) {
          return !notices.some(n => n.kind === 'alert' && sameDates(n) && String(n.day || '') >= String(row.day || ''));
        }
        return !notices.some(n => n.kind === 'reminder' && sameDates(n));
      });
      if (!needsSync.length) continue;
      const members = await activeMembers(user);
      for (const row of needsSync) {
        await db.begin(async tx=>{
          const current=await button(user,row.maintenance_key,tx);
          if (!current || current.last_day!==row.last_maintenance || current.due_day!==row.due_date) return;
          const assigned=await roles(user,current,tx,members);
          if (!assigned.responsible.some(member=>String(member.id)===String(uid))) return;
          const notices=model(user,'maintenancenotification');
          const [retry]=await tx.unsafe(`SELECT 1 FROM ${notices} WHERE kind='retry' AND maintenance_key=$1
            AND recipient_id=$2 AND NOT button_deleted AND last_maintenance=$3 AND due_date=$4`,
            [row.maintenance_key,uid,row.last_maintenance,row.due_date]);
          if(retry) return;
          const type=row.overdue?'alert':'reminder';
          const args=[row.maintenance_key,uid,row.last_maintenance,row.due_date,row.day,row.plan_name,row.button_name||'Botón',row.category_name,displayName(user)];
          let changed = [];
          if(row.overdue) changed=await tx.unsafe(`UPDATE ${notices} SET last_maintenance=$3,due_date=$4,day=$5,
            plan_name=$6,button_name=$7,category_name=$8,responsible_name=$9,
            push_state=CASE WHEN due_date IS DISTINCT FROM $4::date OR last_maintenance IS DISTINCT FROM $3::date THEN 'pending' ELSE push_state END
            WHERE kind='alert' AND maintenance_key=$1 AND recipient_id=$2 AND NOT button_deleted
            AND (day < $5::date OR due_date IS DISTINCT FROM $4::date OR last_maintenance IS DISTINCT FROM $3::date) RETURNING id`,args);
          const withCreatedAt = await hasCreatedAtColumn(user, tx);
          if(!changed.length) changed=await tx.unsafe(`INSERT INTO ${notices}
            (maintenance_key,recipient_id,responsible_id,last_maintenance,due_date,day,plan_name,button_name,category_name,
             responsible_name,kind,sender_name,message,title,description,button_deleted,push_state${withCreatedAt ? ',created_at' : ''})
            VALUES ($1,$2,$2,$3,$4,$5,$6,$7,$8,$9,$10,'','','','',false,'pending'${withCreatedAt ? ',now()' : ''}) ON CONFLICT DO NOTHING RETURNING id`,
            [...args,type]);
          if(changed.length) await touch(user,[uid],tx);
        });
      }
    }
    // Clean stale alert/retry notices for buttons that still exist (never touch orphan fixtures).
    const activeNotices = await q(`SELECT id, maintenance_key::text AS maintenance_key,
        last_maintenance::text AS last_maintenance, due_date::text AS due_date,
        ((${dates})::date + 2)::text AS limit_day
      FROM ${model(user,'maintenancenotification')}
      WHERE recipient_id=$1 AND responsible_id=$1 AND kind IN ('alert','retry')
        AND NOT button_deleted AND maintenance_key IS NOT NULL`, [uid]);
    if (activeNotices?.length) {
      const members = await activeMembers(user);
      const staleIds = [];
      const checkedButtons = new Map();
      for (const notice of activeNotices) {
        const key = String(notice.maintenance_key);
        if (!checkedButtons.has(key)) {
          checkedButtons.set(key, await button(user, key));
        }
        const currentBtn = checkedButtons.get(key);
        if (!currentBtn) continue;
        const assigned = await roles(user, currentBtn, null, members);
        const isStillResponsible = assigned.responsible.some(member => String(member.id) === String(uid));
        const sameDates = (notice.last_maintenance ?? null) === (currentBtn.last_day ?? null)
          && (notice.due_date ?? null) === (currentBtn.due_day ?? null);
        const outOfLead = !currentBtn.due_day || (notice.limit_day && String(currentBtn.due_day) > String(notice.limit_day));
        if (!isStillResponsible || outOfLead || !sameDates) {
          staleIds.push(notice.id);
        }
      }
      if (staleIds.length) {
        const runStale = async tx => {
          await deleteNotificationsSafe(tx, table, tenant(user), 'id = ANY($1::bigint[])', [staleIds]);
          await touch(user, [uid], tx);
        };
        if (db?.begin) await db.begin(runStale);
        else await runStale({unsafe: q});
      }
    }
  }

  function matches(current, notice) {
    return current && current.last_day && current.due_day && current.last_day === notice.last_day && current.due_day === notice.due_day;
  }

  async function accessToReview(user, uid, report, tx, current, cachedMembers = null, resolveRoles = null) {
    if (user.role !== 'administrator' || !report) return false;
    current ??= await button(user, report.maintenance_key, tx);
    if (!current) return false;
    if (user.primary_administrator) return true;
    const assigned = resolveRoles ? await resolveRoles(current) : await roles(user, current, tx, cachedMembers);
    return assigned.supervisors.some(member => String(member.id) === String(uid));
  }

  async function maintenanceOperation(user, opId, tx) {
    check(operationId.test(opId), 'La referencia del informe no es válida.');
    const [row] = await query(tx, `SELECT * FROM app_mobile.operations
      WHERE id=$1::uuid AND company_id=$2::uuid AND principal_id=$3 ${tx ? 'FOR UPDATE' : ''}`,
      [opId, user.company_id, user.principal_id]);
    return row || null;
  }

  async function reportRequest(user, operation, tx) {
    check(operationId.test(operation), 'La referencia del informe no es válida.');
    const [row] = await query(tx, `SELECT * FROM app_mobile.report_requests
      WHERE operation_id=$1 AND company_id=$2 AND principal_id=$3 ${tx ? 'FOR UPDATE' : ''}`,
      [operation, user.company_id, user.principal_id]);
    return row;
  }

  async function reserve(user, uid, noticeId, value) {
    const title = typeof value.title === 'string' ? value.title.trim() : '';
    const description = typeof value.description === 'string' ? value.description.trim() : '';
    check(operationId.test(value.operation_id) && title.length > 0 && title.length <= 120 && description.length <= 2000
      && Number.isInteger(value.photo_count) && value.photo_count >= 0 && value.photo_count <= 3, 'Completa un informe válido.');
    const usedParts = spareParts ? spareParts.parseUsedParts(value.used_parts) : [];
    const existingOp = await maintenanceOperation(user, value.operation_id);
    if (existingOp) {
      check(existingOp.kind === 'maintenance_report', 'La operación corresponde a otro informe.', 409);
      return {committed: existingOp.state === 'committed'};
    }
    const existing = await reportRequest(user, value.operation_id);
    if (existing) return {committed: existing.confirmed};
    if (usedParts.length && spareParts) {
      await spareParts.validateAvailability(user, usedParts);
    }
    const [notice] = await q(`SELECT *,last_maintenance::text AS last_day, due_date::text AS due_day
      FROM ${model(user,'maintenancenotification')} WHERE id=$1 AND recipient_id=$2 AND responsible_id=$2 AND NOT button_deleted`, [noticeId, uid]);
    check(notice && actions.includes(notice.kind), 'La mantención ya no está disponible.', 409);
    const current = await button(user, notice.maintenance_key);
    check(matches(current, notice), 'La programación de la mantención cambió.', 409);
    const assigned = await roles(user, current);
    check(assigned.responsible.some(member => String(member.id) === String(uid)), 'No eres responsable de esta mantención.', 403);
    check(assigned.supervisors.length, 'Asigna un supervisor antes de enviar.', 409);
    const staleUploading = await q(
      `SELECT id FROM ${model(user, 'maintenancesubmission')} WHERE maintenance_key=$1::uuid AND status='uploading' LIMIT 1`,
      [notice.maintenance_key],
    );
    if (staleUploading?.length) {
      const runHeal = async tx => cleanupAbandonedUploading(user, {maintenanceKey: notice.maintenance_key, uid}, tx);
      if (db?.begin) await db.begin(runHeal);
      else await runHeal({unsafe: q});
    }
    const [pendingExisting] = await q(
      `SELECT 1 FROM ${model(user, 'maintenancesubmission')} WHERE maintenance_key=$1::uuid AND status='pending' LIMIT 1`,
      [notice.maintenance_key],
    );
    check(!pendingExisting, 'Ya hay un informe pendiente de revisión para esta mantención.', 409);
    let ids = [];
    if (value.photo_count) {
      const response = await drive(user, '/files/generateIds?space=drive&count=' + value.photo_count);
      check(response.ok, 'No se pudieron reservar las fotografías.', 503);
      ids = (await response.json()).ids;
      check(Array.isArray(ids) && ids.length === value.photo_count && ids.every(id => driveId.test(id)), 'Drive no confirmó las fotografías.', 503);
    }
    const entity = 'maintenance:' + notice.maintenance_key;
    await q(`UPDATE app_mobile.operations SET state='conflict'
      WHERE company_id=$1::uuid AND entity=$2 AND kind='maintenance_report'
        AND state IN ('reserved','uploaded')
        AND (principal_id=$3 OR expires_at < now())`,
      [user.company_id, entity, user.principal_id]);
    const payload = {
      notice_id: noticeId,
      maintenance_key: notice.maintenance_key,
      last_day: notice.last_day,
      due_day: notice.due_day,
      plan_name: notice.plan_name,
      button_name: notice.button_name,
      title,
      description,
      drive_images: ids,
      ...(usedParts.length ? {used_parts: usedParts} : {}),
    };
    try {
      await q(`INSERT INTO app_mobile.operations(id, company_id, principal_id, entity, kind, base_revision, payload)
        VALUES($1::uuid, $2::uuid, $3, $4, 'maintenance_report', $5, $6::jsonb)`,
        [value.operation_id, user.company_id, user.principal_id, entity, `${notice.last_day}:${notice.due_day}`, db.json(payload)]);
    } catch (error) {
      if (error.code === '23505') {
        const retry = await maintenanceOperation(user, value.operation_id);
        if (retry) {
          check(retry.kind === 'maintenance_report', 'La operación corresponde a otro informe.', 409);
          return {committed: retry.state === 'committed'};
        }
        check(false, 'Ya se está enviando un informe para esta mantención. Se reintentará automáticamente.', 423);
      }
      throw error;
    }
    return {committed: false};
  }

  async function upload(user, operation, index, request) {
    const op = await maintenanceOperation(user, operation);
    let id = null;
    if (op && op.kind === 'maintenance_report') {
      if (op.state === 'committed') return {saved: true};
      id = parseImageIds(op.payload?.drive_images)[index - 1];
    } else {
      const ticket = await reportRequest(user, operation);
      check(ticket, 'El informe ya no está disponible.', 404);
      if (ticket.confirmed) return {saved: true};
      const [report] = await q(`SELECT drive_images FROM ${model(user,'maintenancesubmission')} WHERE id=$1 AND status='uploading'`, [ticket.report_id]);
      id = parseImageIds(report?.drive_images)[index - 1];
    }
    check(id && driveId.test(id), 'La foto no corresponde al informe.', 404);
    const contentType = String(request.headers.get('content-type') || '').toLowerCase();
    check(contentType.startsWith('image/jpeg'), 'La foto debe enviarse en formato JPEG.');
    const rawLength = request.headers.get('content-length');
    const hasLength = rawLength !== null && String(rawLength).trim() !== '';
    const declaredLength = hasLength ? Number(rawLength) : NaN;
    if (hasLength) {
      check(Number.isFinite(declaredLength) && declaredLength > 3 && declaredLength <= photoLimit, 'La foto supera el límite o no es JPEG.');
    }
    const photo = new Uint8Array(await request.arrayBuffer());
    check(photo.length > 3 && photo.length <= photoLimit, 'La foto supera el límite permitido.');
    if (hasLength) {
      check(photo.length === declaredLength, 'La imagen se recibió incompleta.');
    }
    check(photo[0] === 255 && photo[1] === 216, 'La imagen no es válida.');
    const {folders} = await credentials(user);
    const metadata = {id, name: 'mantencion-temporal-' + crypto.randomUUID() + '.jpg', mimeType: 'image/jpeg'};
    if (folders.originals) metadata.parents = [folders.originals];
    const boundary = crypto.randomUUID();
    const body = new Blob([`--${boundary}\r\nContent-Type: application/json\r\n\r\n${JSON.stringify(metadata)}\r\n--${boundary}\r\nContent-Type: image/jpeg\r\n\r\n`,photo,`\r\n--${boundary}--\r\n`]);
    const response = await drive(user, 'https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id', {
      method: 'POST', headers: {'Content-Type': 'multipart/related; boundary=' + boundary}, body,
    });
    let verified = response.ok && (await response.json()).id === id;
    if (response.status === 409) {
      const existing = await drive(user, '/files/' + id + '?fields=size,mimeType,trashed');
      if (existing.ok) {
        const item = await existing.json();
        verified = !item.trashed && Number(item.size) === photo.length && item.mimeType === 'image/jpeg';
      }
    }
    check(verified, 'Drive no confirmó la imagen.', 503);
    return {saved: true};
  }

  async function insertNotice(user, tx, kind, recipient, value, message, reportId = null) {
    const withCreatedAt = await hasCreatedAtColumn(user, tx);
    await query(tx, `INSERT INTO ${model(user,'maintenancenotification')}
      (kind,recipient_id,responsible_id,responsible_name,maintenance_key,last_maintenance,due_date,day,
       plan_name,button_name,category_name,sender_name,message,title,description,button_deleted,push_state,review_report_id${withCreatedAt ? ',created_at' : ''})
      VALUES ($1,$2,$3,$4,$5,$6,$7,(${dates})::date,$8,$9,'','',$10,$11,$12,false,'pending',$13${withCreatedAt ? ',now()' : ''})
      ON CONFLICT DO NOTHING`, [kind, recipient, value.submitted_by_id, value.responsible_name, value.maintenance_key,
      value.last_day ?? value.last_maintenance, value.due_day ?? value.due_date, value.plan_name, value.button_name, message,
      kind === 'confirmed' ? value.title : '', kind === 'confirmed' ? value.description : '', reportId]);
  }

  async function confirm(user, uid, operation) {
    const op = await maintenanceOperation(user, operation);
    if (op && op.kind === 'maintenance_report') {
      if (op.state === 'committed') return {committed: true};
      const ids = parseImageIds(op.payload?.drive_images);
      for (const id of ids) {
        const result = await drive(user, '/files/' + id + '?fields=id,trashed');
        check(result.ok && !(await result.json()).trashed, 'Falta confirmar una fotografía.', 503);
      }
      return db.begin(async tx => {
        const locked = await maintenanceOperation(user, operation, tx);
        if (locked?.state === 'committed') return {committed: true};
        const payload = locked.payload;
        const lockedIds = parseImageIds(payload?.drive_images);
        const current = await button(user, payload.maintenance_key, tx);
        check(matches(current, payload), 'La programación de esta mantención cambió.', 409);
        const assigned = await roles(user, current, tx);
        check(assigned.responsible.some(member => String(member.id) === String(uid)), 'No eres responsable de esta mantención.', 403);
        check(assigned.supervisors.length, 'La mantención ya no tiene supervisores.', 409);
        await cleanupAbandonedUploading(user, {maintenanceKey: payload.maintenance_key, uid}, tx);
        const [report] = await tx.unsafe(`INSERT INTO ${model(user,'maintenancesubmission')}
          (maintenance_key,submitted_by_id,status,created_at,last_maintenance,due_date,plan_name,button_name,responsible_name,title,description,drive_images)
          VALUES ($1,$2,'pending',now(),$3,$4,$5,$6,$7,$8,$9,$10::jsonb)
          ON CONFLICT DO NOTHING RETURNING id`, [
            payload.maintenance_key, uid, payload.last_day, payload.due_day,
            payload.plan_name, payload.button_name, displayName(user),
            payload.title, payload.description, db.json(lockedIds),
          ]);
        check(report, 'Ya hay un informe pendiente de revisión para esta mantención.', 409);
        if (Array.isArray(payload.used_parts) && payload.used_parts.length && spareParts) {
          await spareParts.applyUsage(user, uid, payload.used_parts, {
            submissionId: report.id,
            maintenanceKey: payload.maintenance_key,
            note: `Mantención: ${payload.button_name || 'Botón'} (${payload.plan_name || ''})`,
          }, tx);
        }
        const reportValue = {
          submitted_by_id: uid,
          responsible_name: displayName(user),
          maintenance_key: payload.maintenance_key,
          last_day: payload.last_day,
          due_day: payload.due_day,
          plan_name: payload.plan_name,
          button_name: payload.button_name,
          title: payload.title,
          description: payload.description,
        };
        for (const supervisor of assigned.supervisors) {
          await insertNotice(user, tx, 'review', supervisor.id, reportValue, 'Revisa la mantención en tu buzón.', report.id);
        }
        await touch(user, [...assigned.responsible, ...assigned.supervisors].map(member => member.id), tx);
        await tx.unsafe("UPDATE app_mobile.operations SET state='committed' WHERE id=$1::uuid", [locked.id]);
        return {committed: true};
      });
    }
    const ticket = await reportRequest(user, operation);
    check(ticket, 'El informe ya no está disponible.', 404);
    if (ticket.confirmed) return {committed: true};
    const [first] = await q(`SELECT * FROM ${model(user,'maintenancesubmission')} WHERE id=$1 AND status='uploading'`, [ticket.report_id]);
    check(first, 'El informe ya no está disponible.', 409);
    for (const id of parseImageIds(first.drive_images)) {
      const result = await drive(user, '/files/' + id + '?fields=id,trashed');
      check(result.ok && !(await result.json()).trashed, 'Falta confirmar una fotografía.', 503);
    }
    return db.begin(async tx => {
      const current = await button(user, first.maintenance_key, tx);
      const locked = await reportRequest(user, operation, tx);
      if (locked?.confirmed) return {committed: true};
      const [report] = await tx.unsafe(`SELECT *,last_maintenance::text AS last_day,due_date::text AS due_day
        FROM ${model(user,'maintenancesubmission')} WHERE id=$1 AND status='uploading' FOR UPDATE`, [ticket.report_id]);
      check(report && matches(current,report), 'La programación de esta mantención cambió.', 409);
      const assigned = await roles(user,current,tx);
      check(assigned.responsible.some(member => String(member.id) === String(uid)), 'No eres responsable de esta mantención.', 403);
      check(assigned.supervisors.length, 'La mantención ya no tiene supervisores.', 409);
      await tx.unsafe(`UPDATE ${model(user,'maintenancesubmission')} SET status='pending', drive_images=$2::jsonb WHERE id=$1`, [report.id, db.json(parseImageIds(report.drive_images))]);
      for (const supervisor of assigned.supervisors) {
        await insertNotice(user, tx, 'review', supervisor.id, report, 'Revisa la mantención en tu buzón.', report.id);
      }
      await touch(user,[...assigned.responsible,...assigned.supervisors].map(member => member.id),tx);
      await tx.unsafe('UPDATE app_mobile.report_requests SET confirmed=true WHERE operation_id=$1', [operation]);
      return {committed: true};
    });
  }
  async function evidence(user, uid, id, index) {
    const [report] = await q(`SELECT * FROM ${model(user,'maintenancesubmission')} WHERE id=$1 AND status='pending'`,[id]);
    check(await accessToReview(user,uid,report), 'La evidencia ya no está disponible.',404);
    const file = parseImageIds(report.drive_images)[index-1];
    check(file && driveId.test(file), 'La evidencia ya no está disponible.',404);
    const response = await drive(user, '/files/'+file+'?alt=media');
    check(response.ok && response.headers.get('content-type')?.startsWith('image/jpeg'), 'No se pudo recuperar la fotografía.',503);
    return new Response(response.body,{headers:{'Content-Type':'image/jpeg','Cache-Control':'private, no-store','X-Content-Type-Options':'nosniff'}});
  }

  async function cleanup(user, id, images) {
    for (const file of parseImageIds(images)) {
      if (!driveId.test(file)) return;
      const response = await drive(user,'/files/'+file,{method:'DELETE'});
      if (!response.ok && response.status !== 404) return;
    }
    const runCleanup = async (tx) => {
      if (await hasTable(user, 'mobileApp_maintenancepartusage', tx)) {
        await tx.unsafe(`UPDATE ${model(user, 'maintenancepartusage')} SET submission_id=NULL WHERE submission_id=$1`, [id]);
      }
      await deleteNotificationsSafe(tx, table, tenant(user), 'review_report_id=$1', [id]);
      await tx.unsafe(`DELETE FROM ${model(user, 'maintenancesubmission')} WHERE id=$1 AND status='cleanup'`, [id]);
    };
    if (db?.begin) await db.begin(runCleanup);
    else await runCleanup({ unsafe: q });
  }

  async function decide(user, uid, id, decision) {
    check(user.role==='administrator' && ['accept','reject'].includes(decision), 'No puedes revisar este informe.',403);
    const [first] = await q(`SELECT maintenance_key FROM ${model(user,'maintenancesubmission')} WHERE id=$1 AND status='pending'`,[id]);
    check(first,'Esta mantención ya fue revisada.',409);
    const photos = await db.begin(async tx=>{
      const current = await button(user,first.maintenance_key,tx);
      const [report] = await tx.unsafe(`SELECT *,last_maintenance::text AS last_day,due_date::text AS due_day,
          to_char(created_at AT TIME ZONE 'America/Santiago','YYYY-MM-DD') AS performed
        FROM ${model(user,'maintenancesubmission')} WHERE id=$1 AND status='pending' FOR UPDATE`,[id]);
      check(report,'Esta mantención ya fue revisada.',409);
      check(current && await accessToReview(user,uid,report,tx,current),'Solo un supervisor asignado puede revisar este informe.',403);
      const assigned=await roles(user,current,tx);
      const notices=model(user,'maintenancenotification');
      const previousReviewers=await tx.unsafe(`SELECT recipient_id FROM ${notices} WHERE review_report_id=$1`,[id]);
      const affected=[...assigned.supervisors.map(member=>member.id),...assigned.responsible.map(member=>member.id),...(previousReviewers||[]).map(row=>row.recipient_id),uid,report.submitted_by_id].filter(Boolean);
      if(decision==='accept') {
        check(matches(current,report),'Cambió la programación. Rechaza el informe para cerrar la revisión.',409);
        const confirmedParts = spareParts ? await spareParts.confirmUsage(user, {submissionId: report.id}, tx) : [];
        const [next] = await tx.unsafe(`SELECT (CASE $2::text
            WHEN 'days' THEN $1::date + make_interval(days=>$3::int)
            WHEN 'weeks' THEN $1::date + make_interval(weeks=>$3::int)
            WHEN 'months' THEN $1::date + make_interval(months=>$3::int)
            WHEN 'years' THEN $1::date + make_interval(years=>$3::int)
          END)::date::text AS due`,[report.performed,current.maintenance_unit,current.maintenance_interval]);
        check(next.due,'La fecha de la próxima mantención no es válida.',409);
        if (spareParts && await spareParts.hasUsedPartsColumn(user, tx)) {
          await tx.unsafe(`INSERT INTO ${model(user,'latestmaintenance')}(maintenance_key,title,description,performed_on,used_parts)
            VALUES ($1,$2,$3,$4,$5::jsonb) ON CONFLICT(maintenance_key) DO UPDATE
            SET title=EXCLUDED.title,description=EXCLUDED.description,performed_on=EXCLUDED.performed_on,used_parts=EXCLUDED.used_parts`,
            [report.maintenance_key,report.title,report.description,report.performed,db.json(confirmedParts)]);
        } else {
          await tx.unsafe(`INSERT INTO ${model(user,'latestmaintenance')}(maintenance_key,title,description,performed_on)
            VALUES ($1,$2,$3,$4) ON CONFLICT(maintenance_key) DO UPDATE
            SET title=EXCLUDED.title,description=EXCLUDED.description,performed_on=EXCLUDED.performed_on`,
            [report.maintenance_key,report.title,report.description,report.performed]);
        }
        await tx.unsafe(`UPDATE ${model(user,current.marker)} SET last_maintenance=$2,next_maintenance=$3 WHERE id=$1`,
          [current.id,report.performed,next.due]);
        await deleteNotificationsSafe(tx, table, tenant(user), "maintenance_key=$1 AND NOT button_deleted AND kind IN ('alert','reminder','retry')", [report.maintenance_key]);
        for (const recipient of new Set(affected.filter(Boolean).map(String))) {
          const message=String(report.submitted_by_id)===recipient?'Tu mantención fue aceptada con éxito.':'';
          const createdAtSql = await hasCreatedAtColumn(user, tx) ? ', created_at=now()' : '';
          const updated=await tx.unsafe(`UPDATE ${notices} SET responsible_id=$3,responsible_name=$4,last_maintenance=$5,
            due_date=$6,day=(${dates})::date, plan_name=$7,button_name=$8,button_deleted=false,message=$9,title=$10,description=$11,push_state='pending'${createdAtSql}
            WHERE kind='confirmed' AND maintenance_key=$1 AND recipient_id=$2 RETURNING id`,
            [report.maintenance_key,recipient,report.submitted_by_id,report.responsible_name,report.performed,next.due,current.plan_name,report.button_name,message,report.title||'',report.description||'']);
          if(!updated.length) await insertNotice(user,tx,'confirmed',recipient,
            {...report,last_maintenance:report.performed,due_date:next.due,plan_name:current.plan_name},message);
        }
      } else {
        if (spareParts) {
          await spareParts.confirmUsage(user, {submissionId: report.id}, tx);
        }
        const sameCycle = matches(current, report);
        let dueSoonOrSame = sameCycle;
        if (!dueSoonOrSame && current.due_day) {
          const [limitRow] = await tx.unsafe(`SELECT ((${dates})::date + 2)::text AS limit_day`);
          dueSoonOrSame = Boolean(limitRow?.limit_day && String(current.due_day) <= String(limitRow.limit_day));
        }
        if (current.due_day && dueSoonOrSame && assigned.responsible.some(member=>String(member.id)===String(report.submitted_by_id))) {
          await deleteNotificationsSafe(
            tx, table, tenant(user),
            "maintenance_key=$1 AND recipient_id=$2 AND NOT button_deleted AND kind IN ('alert','reminder','retry')",
            [report.maintenance_key, report.submitted_by_id],
          );
          await insertNotice(user,tx,'retry',report.submitted_by_id,
            {...report,last_maintenance:current.last_day,due_date:current.due_day,plan_name:current.plan_name},'Completa la mantención y vuelve a enviar el informe.');
        }
      }
      await deleteNotificationsSafe(tx, table, tenant(user), 'review_report_id=$1', [id]);
      await tx.unsafe(`UPDATE ${model(user,'maintenancesubmission')} SET status='cleanup',title='',description='',
        submitted_by_id=NULL,plan_name='',button_name='',responsible_name='' WHERE id=$1`,[id]);
      await touch(user,affected,tx);
      return parseImageIds(report.drive_images);
    });
    try { await cleanup(user,id,photos); } catch (_) { /* keep the shared cleanup row for retry */ }
    return {saved:true};
  }

  async function dismiss(user, uid, id) {
    const repairTables = await hasRepairTables(user);
    const notices = model(user, 'maintenancenotification');
    await db.begin(async tx=>{
      const [notice] = await tx.unsafe(
        `SELECT * FROM ${notices} WHERE id=$1 AND recipient_id=$2 FOR UPDATE`,
        [id, uid],
      );
      check(notice, 'Esta notificación no se puede quitar.', 404);
      if (repairTables && notice.repair_id) {
        const [doneRepair] = await tx.unsafe(
          `SELECT 1 FROM ${model(user,'defectrepair')} WHERE id=$1::uuid AND status='done'`,
          [notice.repair_id],
        );
        check(doneRepair, 'Esta notificación no se puede quitar.', 404);
      }
      let dismissible = Boolean(notice.button_deleted) || !['alert','reminder','retry','review','defect'].includes(notice.kind);
      if (!dismissible && notice.kind === 'defect' && !notice.button_deleted) {
        if (user.role !== 'administrator') {
          dismissible = true;
        } else if (!user.primary_administrator) {
          const currentBtn = notice.maintenance_key
            ? await button(user, notice.maintenance_key, tx)
            : await buttonByName(user, notice.plan_name, notice.button_name, tx);
          if (currentBtn) {
            const assigned = await roles(user, currentBtn, tx);
            dismissible = !assigned.supervisors.some(member => String(member.id) === String(uid));
          }
        }
      }
      check(dismissible, 'Esta notificación no se puede quitar.', 404);
      await deleteNotificationsSafe(tx, table, tenant(user), 'id=$1 AND recipient_id=$2', [id, uid], {returning: 'id'});
      await touch(user,[uid],tx);
    });
    return {saved:true};
  }

  async function confirmDefect(user, uid, id) {
    check(user.role === 'administrator', 'Solo los administradores pueden confirmar desperfectos.', 403);
    const notices = model(user, 'maintenancenotification');
    await db.begin(async tx => {
      const [notice] = await tx.unsafe(`SELECT * FROM ${notices} WHERE id=$1 AND kind='defect' AND NOT button_deleted FOR UPDATE`, [id]);
      check(notice, 'La alerta de desperfecto ya no está disponible.', 404);
      const currentBtn = notice.maintenance_key
        ? await button(user, notice.maintenance_key, tx)
        : await buttonByName(user, notice.plan_name, notice.button_name, tx);
      const isPrimary = Boolean(user.primary_administrator);
      if (!isPrimary) {
        if (currentBtn) {
          const assigned = await roles(user, currentBtn, tx);
          check(assigned.supervisors.some(member => String(member.id) === String(uid)), 'No tienes permiso para confirmar este desperfecto.', 403);
        } else {
          check(String(notice.recipient_id) === String(uid), 'No tienes permiso para confirmar este desperfecto.', 403);
        }
      }
      let deleted;
      if (!isPrimary && !currentBtn) {
        deleted = await deleteNotificationsSafe(tx, table, tenant(user), 'id=$1', [notice.id], { returning: 'recipient_id' });
      } else if (notice.maintenance_key && notice.title) {
        deleted = await deleteNotificationsSafe(
          tx, table, tenant(user),
          `kind='defect' AND NOT button_deleted AND (
             id=$1
             OR (maintenance_key=$2::uuid AND title=$3)
             OR (plan_name=$4 AND button_name=$5 AND description=$6 AND (message=$7 OR title='' OR maintenance_key IS NULL))
           )`,
          [notice.id, notice.maintenance_key, notice.title, notice.plan_name, notice.button_name, notice.description, notice.message],
          { returning: 'recipient_id' },
        );
      } else {
        deleted = await deleteNotificationsSafe(
          tx, table, tenant(user),
          `kind='defect' AND NOT button_deleted AND (
             id=$1
             OR (plan_name=$2 AND button_name=$3 AND description=$4 AND (message=$5 OR title='' OR maintenance_key IS NULL))
           )`,
          [notice.id, notice.plan_name, notice.button_name, notice.description, notice.message],
          { returning: 'recipient_id' },
        );
      }
      await touch(user, deleted.map(r => r.recipient_id), tx);
    });
    return {confirmed: true};
  }

  async function reply(user, uid, id, input) {
    const message=typeof input==='string'?input.trim():'';
    check(message.length>0 && message.length<=2000,'Escribe un mensaje de hasta 2.000 caracteres.');
    await db.begin(async tx=>{
      const [notice]=await tx.unsafe(`SELECT * FROM ${model(user,'maintenancenotification')} WHERE id=$1
        AND recipient_id=$2 AND kind='alert' AND NOT button_deleted`,[id,uid]);
      check(notice?.responsible_id,'Este aviso ya no está disponible.',404);
      const current=await button(user,notice.maintenance_key,tx);
      check(current && await accessToReview(user,uid,notice,tx,current),'Solo un supervisor asignado puede responder.',403);
      const [active] = await tx.unsafe(`SELECT 1 FROM ${table(tenant(user),'auth_user')} WHERE id=$1 AND is_active`,[notice.responsible_id]);
      check(active,'La cuenta responsable ya no está disponible.',409);
      const withCreatedAt = await hasCreatedAtColumn(user, tx);
      const outgoing=await tx.unsafe(`INSERT INTO ${model(user,'maintenancenotification')}
        (kind,recipient_id,responsible_id,responsible_name,maintenance_key,last_maintenance,due_date,day,
        plan_name,button_name,category_name,sender_name,message,title,description,button_deleted,push_state,reply_to_id${withCreatedAt ? ',created_at' : ''})
        VALUES ('reply',$1,$1,$2,$3,$4,$5,(${dates})::date,$6,$7,$8,$9,$10,'','',false,'pending',$11${withCreatedAt ? ',now()' : ''}) RETURNING id`,
        [notice.responsible_id,notice.responsible_name,notice.maintenance_key,current.last_day,current.due_day,
          notice.plan_name,notice.button_name,notice.category_name,displayName(user), message,id]);
      if(outgoing.length) await touch(user,[notice.responsible_id],tx);
    });
    return {saved:true};
  }

  async function announce(user, data, members) {
    check(user.role === 'administrator', 'Solo los administradores pueden enviar avisos.', 403);
    const title = typeof data.title === 'string' ? data.title.trim() : '';
    const message = typeof data.message === 'string' ? data.message.trim() : '';
    check(title.length > 0 && title.length <= 120 && message.length > 0 && message.length <= 2000,
      'Completa el título y el mensaje.');
    const valid = new Set(members.map(member => String(member.id)));
    const ids = data.all_users === true ? [...valid] : Array.isArray(data.recipients) ? [...new Set(data.recipients)] : [];
    check(ids.length && ids.every(id => valid.has(id)), 'Elige usuarios activos de tu empresa.');
    await db.begin(async tx=>{
      const withCreatedAt = await hasCreatedAtColumn(user, tx);
      await tx.unsafe(`INSERT INTO ${model(user, 'maintenancenotification')}
        (kind,recipient_id,responsible_name,day,plan_name,button_name,category_name,sender_name,message,title,description,button_deleted,push_state${withCreatedAt ? ',created_at' : ''})
        SELECT 'general',target, '', (${dates})::date, '', '', '', $2, $3, $4, '', false, 'pending'${withCreatedAt ? ', now()' : ''}
        FROM unnest($1::bigint[]) AS target`,[ids,displayName(user),message,title]);
      await touch(user,ids,tx);
    });
    return {count: ids.length};
  }
  return {snapshot, revision, reserve, upload, confirm, decide, evidence, dismiss, confirmDefect, reply, announce, cleanup, button, roles, repairReviewers, mayView, touch, hasCreatedAtColumn, activeMembers};
}
