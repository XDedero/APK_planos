/** Spare parts inventory, atomic stock consumption and low-stock alerts. */
import {deleteNotificationsSafe} from './tenant_cleanup.mjs';

const dates = "to_char(now() AT TIME ZONE 'America/Santiago','YYYY-MM-DD')";
const uuid = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
export const MAX_PART_QUANTITY = 100000;

const MOVEMENT_LABELS = {
  initial: 'Stock inicial',
  restock: 'Reposición',
  adjust: 'Ajuste manual',
  maintenance: 'Consumo en mantención',
  reversal: 'Devolución por rechazo',
};

function normalizeName(value) {
  return String(value || '').trim().split(/\s+/).filter(Boolean).join(' ');
}

function stockState(part) {
  if (part.stock === null || part.stock === undefined) return 'none';
  if (Number(part.stock) === 0) return 'out';
  if (isLowStock(part)) return 'low';
  return 'ok';
}

function isLowStock(part) {
  return (
    part.stock !== null && part.stock !== undefined
    && part.min_stock !== null && part.min_stock !== undefined
    && Number(part.stock) <= Number(part.min_stock)
  );
}

function shouldAlert(part) {
  return Boolean((part.is_mandatory || part.alert_enabled) && isLowStock(part));
}

export function serializePart(part, preferredCategoryId = '') {
  const categoryId = part.category_id ? String(part.category_id) : null;
  const preferred = preferredCategoryId ? String(preferredCategoryId) : '';
  return {
    id: Number(part.id),
    name: part.name,
    code: part.code || '',
    description: part.description || '',
    is_mandatory: Boolean(part.is_mandatory),
    stock: part.stock === null || part.stock === undefined ? null : Number(part.stock),
    min_stock: part.min_stock === null || part.min_stock === undefined ? null : Number(part.min_stock),
    alert_enabled: Boolean(part.alert_enabled),
    low_stock_alert_active: Boolean(part.low_stock_alert_active),
    is_low_stock: isLowStock(part),
    category_id: categoryId,
    category_name: part.category_name || '',
    category_match: Boolean(preferred && categoryId && preferred === categoryId),
    stock_state: stockState(part),
  };
}

export function createSpareParts({db, q, table, tenant, requireValue: check, inbox}) {
  const model = (user, name) => table(tenant(user), 'mobileApp_' + name);
  const query = (tx, text, args = []) => tx ? tx.unsafe(text, args) : q(text, args);
  const knownTables = new Set();
  const knownUsedPartsCol = new Set();
  const knownNoticeCreatedAt = new Map();
  const knownNoticeSparePartCol = new Map();

  async function hasTable(user, name, tx) {
    const key = `${tenant(user)}:${name}`;
    if (knownTables.has(key)) return true;
    const rows = await query(tx, `SELECT 1 FROM information_schema.tables
      WHERE table_schema=$1 AND table_name=$2`, [tenant(user), name]);
    if (rows.length) knownTables.add(key);
    return rows.length > 0;
  }

  async function hasNoticeSparePartColumn(user, tx) {
    const schema = tenant(user);
    if (knownNoticeSparePartCol.get(schema) === true) return true;
    const rows = await query(tx, `SELECT 1 FROM information_schema.columns
      WHERE table_schema=$1 AND table_name='mobileApp_maintenancenotification' AND column_name='spare_part_id'`, [schema]);
    if (rows?.length) {
      knownNoticeSparePartCol.set(schema, true);
      return true;
    }
    return false;
  }

  async function hasNotificationCreatedAt(user, tx) {
    if (inbox?.hasCreatedAtColumn) {
      return inbox.hasCreatedAtColumn(user, tx);
    }
    const schema = tenant(user);
    if (!knownNoticeCreatedAt.has(schema)) {
      const rows = await query(tx, `SELECT 1 FROM information_schema.columns
        WHERE table_schema=$1 AND table_name='mobileApp_maintenancenotification' AND column_name='created_at'`, [schema]);
      knownNoticeCreatedAt.set(schema, Boolean(rows?.length));
    }
    return knownNoticeCreatedAt.get(schema);
  }

  async function hasTables(user, tx) {
    const schema = tenant(user);
    if (knownTables.has(schema)) return true;
    const rows = await query(tx, `SELECT 1 FROM information_schema.tables
      WHERE table_schema=$1 AND table_name='mobileApp_sparepart'`, [schema]);
    if (rows.length) knownTables.add(schema);
    return rows.length > 0;
  }

  async function hasUsedPartsColumn(user, tx) {
    const schema = tenant(user);
    if (knownUsedPartsCol.has(schema)) return true;
    const rows = await query(tx, `SELECT 1 FROM information_schema.columns
      WHERE table_schema=$1 AND table_name='mobileApp_latestmaintenance' AND column_name='used_parts'`, [schema]);
    if (rows.length) knownUsedPartsCol.add(schema);
    return rows.length > 0;
  }

  function parseOptionalInt(value, fieldLabel) {
    if (value === null || value === undefined || value === '') return null;
    check(typeof value !== 'boolean', `El valor de ${fieldLabel} debe ser un número entero.`);
    const num = Number(value);
    check(Number.isInteger(num), `El valor de ${fieldLabel} debe ser un número entero.`);
    check(num >= 0, `El valor de ${fieldLabel} no puede ser negativo.`);
    return num;
  }

  function parsePositiveInt(value, fieldLabel) {
    check(typeof value !== 'boolean' && value !== null && value !== undefined && value !== '',
      `Selecciona un ${fieldLabel.toLowerCase()} válido.`);
    const num = Number(value);
    check(Number.isInteger(num) && num > 0, `Selecciona un ${fieldLabel.toLowerCase()} válido.`);
    return num;
  }

  function cleanText(value, limit, fieldLabel, defaultValue = '') {
    if (value === undefined || value === null) return defaultValue;
    check(typeof value === 'string', `El campo ${fieldLabel} debe ser texto.`);
    const cleaned = value.trim();
    check(cleaned.length <= limit, `El campo supera el máximo de ${limit} caracteres.`);
    return cleaned;
  }

  function parseUsedParts(raw) {
    if (raw === null || raw === undefined || raw === '') return [];
    let data = raw;
    if (typeof raw === 'string') {
      const stripped = raw.trim();
      if (!stripped) return [];
      try {
        data = JSON.parse(stripped);
      } catch {
        check(false, 'El formato de los repuestos seleccionados no es válido.');
      }
    }
    check(Array.isArray(data), 'La lista de repuestos seleccionados no es válida.');
    const merged = new Map();
    const order = [];
    for (const row of data) {
      check(row && typeof row === 'object' && !Array.isArray(row),
        'Cada repuesto seleccionado debe incluir identificador y cantidad.');
      const rawId = row.spare_part_id;
      const rawQty = row.quantity;
      check(typeof rawId !== 'boolean' && rawId !== null && rawId !== undefined && rawId !== '',
        'Selecciona un repuesto válido.');
      const partId = Number(rawId);
      check(Number.isInteger(partId) && partId > 0, 'Selecciona un repuesto válido.');
      check(typeof rawQty !== 'boolean' && rawQty !== null && rawQty !== undefined && rawQty !== '',
        'Indica la cantidad utilizada de cada repuesto.');
      const qty = Number(rawQty);
      check(Number.isInteger(qty), 'La cantidad utilizada debe ser un número entero.');
      check(qty >= 1 && qty <= MAX_PART_QUANTITY,
        `La cantidad por repuesto debe estar entre 1 y ${MAX_PART_QUANTITY}.`);
      if (!merged.has(partId)) {
        order.push(partId);
        merged.set(partId, 0);
      }
      merged.set(partId, merged.get(partId) + qty);
      check(merged.get(partId) <= MAX_PART_QUANTITY,
        `La cantidad por repuesto debe estar entre 1 y ${MAX_PART_QUANTITY}.`);
    }
    return order.map(id => ({spare_part_id: id, quantity: merged.get(id)}));
  }

  async function summary(user, tx) {
    const [row] = await query(tx, `SELECT count(*)::int AS total,
        count(*) FILTER (WHERE is_mandatory)::int AS mandatory,
        count(*) FILTER (WHERE stock IS NOT NULL AND min_stock IS NOT NULL AND stock <= min_stock)::int AS low_stock
      FROM ${model(user, 'sparepart')}`);
    return {
      total: Number(row?.total || 0),
      mandatory: Number(row?.mandatory || 0),
      low_stock: Number(row?.low_stock || 0),
    };
  }

  async function categoriesList(user, tx) {
    const rows = await query(tx, `SELECT id::text AS id, name FROM ${model(user, 'buttoncategory')} ORDER BY name, id`);
    return rows.map(row => ({id: row.id, name: row.name}));
  }

  async function syncLowStockAlerts(user, parts, tx) {
    if (!parts?.length) return;
    let adminIds = null;
    const touched = new Set();
    for (const part of parts) {
      if (shouldAlert(part)) {
        if (!part.low_stock_alert_active) {
          if (adminIds === null) {
            const admins = await query(tx, `SELECT u.id
              FROM ${table(tenant(user), 'auth_user')} u
              LEFT JOIN ${model(user, 'userprofile')} p ON p.user_id=u.id
              WHERE u.is_active AND coalesce(p.role, CASE WHEN u.is_superuser OR u.is_staff THEN 'administrator' ELSE 'viewer' END)='administrator'`);
            adminIds = admins.map(row => row.id).filter(Boolean);
          }
          const categoryName = (part.category_name || '').slice(0, 80);
          const title = `Stock bajo: ${part.name}`.slice(0, 120);
          const kindLabel = part.is_mandatory ? 'Obligatorio' : 'No obligatorio';
          const message = `El repuesto "${part.name}" (${kindLabel}) tiene ${part.stock} unidad(es) disponible(s) (límite configurado: ${part.min_stock}).`;
          if (adminIds.length) {
            const withCreatedAt = await hasNotificationCreatedAt(user, tx);
            await query(tx, `INSERT INTO ${model(user, 'maintenancenotification')}
              (kind, spare_part_id, recipient_id, responsible_id, responsible_name, maintenance_key,
               day, plan_name, button_name, category_name, sender_name, message, title, description, button_deleted, push_state${withCreatedAt ? ', created_at' : ''})
              SELECT 'low_stock', $1::bigint, target, NULL, '', NULL, (${dates})::date,
                     'Inventario de repuestos', $2, $3, '', $4, $5, '', false, 'pending'${withCreatedAt ? ', now()' : ''}
              FROM unnest($6::bigint[]) AS target`,
              [part.id, String(part.name || '').slice(0, 255), categoryName, message, title, adminIds]);
            for (const id of adminIds) touched.add(id);
          }
          await query(tx, `UPDATE ${model(user, 'sparepart')} SET low_stock_alert_active=true WHERE id=$1`, [part.id]);
          part.low_stock_alert_active = true;
        }
      } else {
        if (await hasNoticeSparePartColumn(user, tx)) {
          const removed = await deleteNotificationsSafe(
            tx || {unsafe: q}, table, tenant(user),
            "kind='low_stock' AND spare_part_id=$1",
            [part.id],
            {returning: 'recipient_id'},
          );
          for (const row of (removed || [])) if (row?.recipient_id) touched.add(row.recipient_id);
        }
        if (part.low_stock_alert_active) {
          await query(tx, `UPDATE ${model(user, 'sparepart')} SET low_stock_alert_active=false WHERE id=$1`, [part.id]);
          part.low_stock_alert_active = false;
        }
      }
    }
    if (touched.size && inbox?.touch) {
      await inbox.touch(user, [...touched], tx);
    }
  }

  function checkAvailability(partMap, items) {
    for (const {spare_part_id: partId, quantity: qty} of items) {
      const part = partMap.get(Number(partId));
      check(part, 'Uno de los repuestos seleccionados ya no está disponible en el inventario.');
      check(part.stock === null || part.stock === undefined || Number(part.stock) >= qty,
        `Stock insuficiente para "${part.name}": disponible ${part.stock}, solicitado ${qty}.`);
    }
  }

  async function validateAvailability(user, items, tx) {
    if (!items?.length) return;
    check(await hasTables(user, tx), 'El inventario de repuestos aún no está habilitado en este espacio.', 503);
    const ids = [...new Set(items.map(item => Number(item.spare_part_id)))];
    const rows = await query(tx, `SELECT s.*, coalesce(c.name, '') AS category_name
      FROM ${model(user, 'sparepart')} s
      LEFT JOIN ${model(user, 'buttoncategory')} c ON c.id=s.category_id
      WHERE s.id = ANY($1::bigint[])`, [ids]);
    const map = new Map(rows.map(row => [Number(row.id), row]));
    checkAvailability(map, items);
  }

  async function applyUsage(user, uid, items, {submissionId = null, repairId = null, maintenanceKey = null, note = ''} = {}, tx) {
    if (!items?.length) return [];
    check(await hasTables(user, tx), 'El inventario de repuestos aún no está habilitado en este espacio.', 503);
    const ids = [...new Set(items.map(item => Number(item.spare_part_id)))].sort((a, b) => a - b);
    const locked = await query(tx, `SELECT s.*, coalesce(c.name, '') AS category_name
      FROM ${model(user, 'sparepart')} s
      LEFT JOIN ${model(user, 'buttoncategory')} c ON c.id=s.category_id
      WHERE s.id = ANY($1::bigint[]) ORDER BY s.id FOR UPDATE OF s`, [ids]);
    const partMap = new Map(locked.map(row => [Number(row.id), row]));
    checkAvailability(partMap, items);

    const changedParts = [];
    const usages = [];
    const cleanedNote = String(note || '').slice(0, 255);
    for (const {spare_part_id: partId, quantity: qty} of items) {
      const part = partMap.get(Number(partId));
      const deducted = part.stock !== null && part.stock !== undefined;
      if (deducted) {
        part.stock = Number(part.stock) - qty;
        await query(tx, `UPDATE ${model(user, 'sparepart')} SET stock=$2, updated_at=now() WHERE id=$1`, [part.id, part.stock]);
        changedParts.push(part);
        await query(tx, `INSERT INTO ${model(user, 'sparepartmovement')}
          (spare_part_id, movement_type, delta, stock_after, note, actor_id, created_at)
          VALUES ($1, 'maintenance', $2, $3, $4, $5, now())`,
          [part.id, -qty, part.stock, cleanedNote, uid || null]);
      }
      const catName = (part.category_name || '').slice(0, 80);
      await query(tx, `INSERT INTO ${model(user, 'maintenancepartusage')}
        (submission_id, repair_id, maintenance_key, spare_part_id, part_name, part_code, category_name,
         is_mandatory, quantity, stock_deducted, status, created_by_id, created_at)
        VALUES ($1, $2::uuid, $3::uuid, $4, $5, $6, $7, $8, $9, $10, 'reserved', $11, now())`,
        [submissionId, repairId, maintenanceKey, part.id, String(part.name || '').slice(0, 120),
         String(part.code || '').slice(0, 60), catName, Boolean(part.is_mandatory), qty, deducted, uid || null]);
      usages.push({
        name: String(part.name || '').slice(0, 120),
        code: String(part.code || '').slice(0, 60),
        quantity: qty,
        category_name: catName,
        is_mandatory: Boolean(part.is_mandatory),
      });
    }
    if (changedParts.length) {
      await syncLowStockAlerts(user, changedParts, tx);
    }
    return usages;
  }

  function formatUsageSummary(rows) {
    return rows.map(row => ({
      name: row.part_name,
      code: row.part_code || '',
      quantity: Number(row.quantity),
      category_name: row.category_name || '',
      is_mandatory: Boolean(row.is_mandatory),
    }));
  }

  async function confirmUsage(user, {submissionId = null, repairId = null} = {}, tx) {
    if (!(await hasTables(user, tx))) return [];
    let rows = [];
    if (submissionId !== null && submissionId !== undefined) {
      rows = await query(tx, `UPDATE ${model(user, 'maintenancepartusage')}
        SET status='applied' WHERE submission_id=$1 AND status='reserved'
        RETURNING id, part_name, part_code, quantity, category_name, is_mandatory`, [submissionId]);
    } else if (repairId) {
      rows = await query(tx, `UPDATE ${model(user, 'maintenancepartusage')}
        SET status='applied' WHERE repair_id=$1::uuid AND status='reserved'
        RETURNING id, part_name, part_code, quantity, category_name, is_mandatory`, [repairId]);
    }
    rows.sort((a, b) => Number(a.id) - Number(b.id));
    return formatUsageSummary(rows);
  }

  async function appliedUsageForRepair(user, repairId, tx) {
    if (!repairId || !(await hasTables(user, tx))) return [];
    const rows = await query(tx, `SELECT id, part_name, part_code, quantity, category_name, is_mandatory
      FROM ${model(user, 'maintenancepartusage')}
      WHERE repair_id=$1::uuid AND status='applied' ORDER BY id`, [repairId]);
    return formatUsageSummary(rows);
  }

  async function reservedUsageForSubmissions(user, submissionIds, tx) {
    const map = new Map();
    const ids = [...new Set((submissionIds || []).filter(Boolean).map(Number).filter(Number.isInteger))];
    if (!ids.length || !(await hasTables(user, tx))) return map;
    const rows = await query(tx, `SELECT submission_id, id, part_name, part_code, quantity, category_name, is_mandatory
      FROM ${model(user, 'maintenancepartusage')}
      WHERE submission_id = ANY($1::bigint[]) AND status='reserved' ORDER BY id`, [ids]);
    for (const row of rows) {
      const key = String(row.submission_id);
      const list = map.get(key) || [];
      list.push({
        name: row.part_name,
        code: row.part_code || '',
        quantity: Number(row.quantity),
        category_name: row.category_name || '',
        is_mandatory: Boolean(row.is_mandatory),
      });
      map.set(key, list);
    }
    return map;
  }

  async function reservedUsageForRepairs(user, repairIds, tx) {
    const map = new Map();
    const ids = [...new Set((repairIds || []).filter(Boolean).map(String))];
    if (!ids.length || !(await hasTables(user, tx))) return map;
    const rows = await query(tx, `SELECT repair_id::text AS repair_id, id, part_name, part_code, quantity, category_name, is_mandatory
      FROM ${model(user, 'maintenancepartusage')}
      WHERE repair_id = ANY($1::uuid[]) AND status='reserved' ORDER BY id`, [ids]);
    for (const row of rows) {
      const key = String(row.repair_id);
      const list = map.get(key) || [];
      list.push({
        name: row.part_name,
        code: row.part_code || '',
        quantity: Number(row.quantity),
        category_name: row.category_name || '',
        is_mandatory: Boolean(row.is_mandatory),
      });
      map.set(key, list);
    }
    return map;
  }

  async function restoreUsage(user, uid, {submissionId = null, repairId = null, note = 'Devolución por rechazo de mantención'} = {}, tx) {
    if (!(await hasTables(user, tx))) return;
    let usages = [];
    if (submissionId !== null && submissionId !== undefined) {
      usages = await query(tx, `SELECT * FROM ${model(user, 'maintenancepartusage')}
        WHERE submission_id=$1 AND status='reserved' ORDER BY id FOR UPDATE`, [submissionId]);
    } else if (repairId) {
      usages = await query(tx, `SELECT * FROM ${model(user, 'maintenancepartusage')}
        WHERE repair_id=$1::uuid AND status='reserved' ORDER BY id FOR UPDATE`, [repairId]);
    }
    if (!usages.length) return;
    const partIds = [...new Set(usages.filter(u => u.stock_deducted && u.spare_part_id).map(u => Number(u.spare_part_id)))].sort((a, b) => a - b);
    const partMap = new Map();
    if (partIds.length) {
      const locked = await query(tx, `SELECT s.*, coalesce(c.name, '') AS category_name
        FROM ${model(user, 'sparepart')} s
        LEFT JOIN ${model(user, 'buttoncategory')} c ON c.id=s.category_id
        WHERE s.id = ANY($1::bigint[]) ORDER BY s.id FOR UPDATE OF s`, [partIds]);
      for (const row of locked) partMap.set(Number(row.id), row);
    }
    const restoredParts = [];
    const seenParts = new Set();
    const cleanedNote = String(note || '').slice(0, 255);
    for (const usage of usages) {
      if (usage.stock_deducted && usage.spare_part_id && partMap.has(Number(usage.spare_part_id))) {
        const part = partMap.get(Number(usage.spare_part_id));
        if (part.stock !== null && part.stock !== undefined) {
          part.stock = Number(part.stock) + Number(usage.quantity);
          await query(tx, `UPDATE ${model(user, 'sparepart')} SET stock=$2, updated_at=now() WHERE id=$1`, [part.id, part.stock]);
          if (!seenParts.has(part.id)) {
            seenParts.add(part.id);
            restoredParts.push(part);
          }
          await query(tx, `INSERT INTO ${model(user, 'sparepartmovement')}
            (spare_part_id, movement_type, delta, stock_after, note, actor_id, created_at)
            VALUES ($1, 'reversal', $2, $3, $4, $5, now())`,
            [part.id, Number(usage.quantity), part.stock, cleanedNote, uid || null]);
        }
      }
    }
    await query(tx, `UPDATE ${model(user, 'maintenancepartusage')} SET status='restored' WHERE id = ANY($1::bigint[])`,
      [usages.map(u => u.id)]);
    if (restoredParts.length) {
      await syncLowStockAlerts(user, restoredParts, tx);
    }
  }

  async function list(user, params = {}) {
    const categories = await categoriesList(user);
    const canManage = user.role === 'administrator';
    if (!(await hasTables(user))) {
      return {parts: [], categories, can_manage: canManage, summary: {total: 0, mandatory: 0, low_stock: 0}};
    }
    const cleanedQuery = normalizeName(params.q || '');
    const preferred = uuid.test(String(params.category_id || '').trim()) ? String(params.category_id).trim() : '';
    const filterCat = String(params.filter_category || '').trim();
    const mandatory = String(params.mandatory || '').trim();
    const stockStateFilter = String(params.stock_state || '').trim();

    const where = [];
    const args = [];
    const pushArg = val => {
      args.push(val);
      return '$' + args.length;
    };

    if (cleanedQuery) {
      const p = pushArg('%' + cleanedQuery + '%');
      where.push(`(s.name ILIKE ${p} OR s.code ILIKE ${p} OR s.description ILIKE ${p} OR coalesce(c.name,'') ILIKE ${p})`);
    }
    if (mandatory === 'required') where.push('s.is_mandatory = true');
    else if (mandatory === 'optional') where.push('s.is_mandatory = false');

    if (filterCat === 'none') {
      where.push('s.category_id IS NULL');
    } else if (filterCat) {
      if (uuid.test(filterCat)) {
        const p = pushArg(filterCat);
        where.push(`s.category_id = ${p}::uuid`);
      } else {
        where.push('false');
      }
    }

    if (stockStateFilter === 'low') {
      where.push('s.stock IS NOT NULL AND s.min_stock IS NOT NULL AND s.stock <= s.min_stock');
    } else if (stockStateFilter === 'out') {
      where.push('s.stock = 0');
    }

    let orderBy = 's.name_key, s.id';
    if (preferred) {
      const p = pushArg(preferred);
      orderBy = `CASE WHEN s.category_id = ${p}::uuid THEN 0 ELSE 1 END, s.name_key, s.id`;
    }

    const sql = `SELECT s.*, coalesce(c.name, '') AS category_name
      FROM ${model(user, 'sparepart')} s
      LEFT JOIN ${model(user, 'buttoncategory')} c ON c.id=s.category_id
      ${where.length ? 'WHERE ' + where.join(' AND ') : ''}
      ORDER BY ${orderBy}`;
    const rows = await q(sql, args);
    return {
      parts: rows.map(row => serializePart(row, preferred)),
      categories,
      can_manage: canManage,
      summary: await summary(user),
    };
  }

  async function manage(user, uid, data = {}) {
    check(user.role === 'administrator', 'Solo los administradores pueden modificar el inventario de repuestos.', 403);
    check(await hasTables(user), 'El inventario de repuestos aún no está habilitado en este espacio.', 503);
    let action = data.action;
    const rawId = data.id;
    check([undefined, null, '', 'create', 'update', 'delete'].includes(action), 'La acción indicada no es válida.');
    if (!action) action = rawId ? 'update' : 'create';
    const partId = (action === 'update' || action === 'delete') ? parsePositiveInt(rawId, 'Repuesto') : null;

    return db.begin(async tx => {
      if (action === 'delete') {
        const existing = await tx.unsafe(`SELECT id FROM ${model(user, 'sparepart')} WHERE id=$1 FOR UPDATE`, [partId]);
        check(existing.length, 'El repuesto seleccionado no existe.', 404);
        if (await hasTable(user, 'mobileApp_sparepartmovement', tx)) {
          await tx.unsafe(`DELETE FROM ${model(user, 'sparepartmovement')} WHERE spare_part_id=$1`, [partId]);
        }
        if (await hasTable(user, 'mobileApp_maintenancepartusage', tx)) {
          await tx.unsafe(`UPDATE ${model(user, 'maintenancepartusage')} SET spare_part_id=NULL WHERE spare_part_id=$1`, [partId]);
        }
        if (await hasNoticeSparePartColumn(user, tx)) {
          const removedAlerts = await deleteNotificationsSafe(
            tx, table, tenant(user),
            "kind='low_stock' AND spare_part_id=$1",
            [partId],
            {returning: 'recipient_id'},
          );
          if (removedAlerts?.length && inbox?.touch) {
            await inbox.touch(user, removedAlerts.map(r => r.recipient_id).filter(Boolean), tx);
          }
          await tx.unsafe(`UPDATE ${model(user, 'maintenancenotification')} SET spare_part_id=NULL WHERE spare_part_id=$1`, [partId]);
        }
        const removed = await tx.unsafe(`DELETE FROM ${model(user, 'sparepart')} WHERE id=$1 RETURNING id`, [partId]);
        check(removed.length, 'El repuesto seleccionado no existe.', 404);
        return {deleted: true, summary: await summary(user, tx)};
      }

      const created = action === 'create';
      let existing = null;
      if (!created) {
        const rows = await tx.unsafe(`SELECT s.*, coalesce(c.name, '') AS category_name
          FROM ${model(user, 'sparepart')} s
          LEFT JOIN ${model(user, 'buttoncategory')} c ON c.id=s.category_id
          WHERE s.id=$1 FOR UPDATE OF s`, [partId]);
        check(rows.length, 'El repuesto seleccionado no existe.', 404);
        existing = rows[0];
      }
      const previousStock = created ? null : (existing.stock === null || existing.stock === undefined ? null : Number(existing.stock));

      const name = normalizeName(cleanText(data.name, 120, 'name', created ? '' : existing.name));
      check(name.length > 0, 'Ingresa un nombre para el repuesto.');
      const nameKey = name.toLowerCase();
      const code = normalizeName(cleanText(data.code, 60, 'code', created ? '' : (existing.code || '')));
      const description = cleanText(data.description, 2000, 'description', created ? '' : (existing.description || ''));

      const mandatory = data.is_mandatory !== undefined ? data.is_mandatory : (created ? true : Boolean(existing.is_mandatory));
      check(typeof mandatory === 'boolean', 'Indica si el repuesto es obligatorio o no obligatorio.');

      const rawStock = data.stock !== undefined ? data.stock : (created ? null : existing.stock);
      const rawMin = data.min_stock !== undefined ? data.min_stock : (created ? null : existing.min_stock);
      const stock = parseOptionalInt(rawStock, 'stock');
      let minStock = parseOptionalInt(rawMin, 'cantidad límite');
      check(stock === null || stock <= MAX_PART_QUANTITY * 10, 'El stock indicado es demasiado alto.');
      check(minStock === null || minStock <= MAX_PART_QUANTITY * 10, 'La cantidad límite indicada es demasiado alta.');

      let alertEnabled;
      if (Object.prototype.hasOwnProperty.call(data, 'alert_enabled')) {
        check(typeof data.alert_enabled === 'boolean', 'Indica si la alerta por límite está activada.');
        alertEnabled = data.alert_enabled;
      } else {
        alertEnabled = mandatory ? true : (created ? false : Boolean(existing.alert_enabled));
      }

      if (mandatory) {
        check(stock !== null, 'Los repuestos obligatorios deben tener stock definido.');
        check(minStock !== null, 'Los repuestos obligatorios deben tener una cantidad límite.');
        check(alertEnabled, 'Los repuestos obligatorios siempre mantienen la alerta activa.');
      } else if (stock === null) {
        check(!alertEnabled, 'Para activar la alerta en un repuesto no obligatorio debes definir stock.');
        minStock = null;
      } else if (alertEnabled) {
        check(minStock !== null, 'Indica la cantidad límite para activar la alerta de stock.');
      }

      let categoryId = created ? null : existing.category_id;
      let categoryName = created ? '' : (existing.category_name || '');
      if (Object.prototype.hasOwnProperty.call(data, 'category_id')) {
        const rawCat = data.category_id;
        if (rawCat === null || rawCat === undefined || rawCat === '') {
          categoryId = null;
          categoryName = '';
        } else {
          const catStr = String(rawCat).trim();
          check(uuid.test(catStr), 'La categoría seleccionada no es válida.');
          const cats = await tx.unsafe(`SELECT id::text AS id, name FROM ${model(user, 'buttoncategory')} WHERE id=$1::uuid`, [catStr]);
          check(cats.length, 'La categoría seleccionada ya no existe.');
          categoryId = cats[0].id;
          categoryName = cats[0].name;
        }
      }

      let saved;
      try {
        if (created) {
          const [inserted] = await tx.unsafe(`INSERT INTO ${model(user, 'sparepart')}
            (name, name_key, code, description, is_mandatory, stock, min_stock, alert_enabled, low_stock_alert_active,
             category_id, created_by_id, updated_by_id, created_at, updated_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, false, $9::uuid, $10, $10, now(), now()) RETURNING *`,
            [name, nameKey, code, description, mandatory, stock, minStock, alertEnabled, categoryId, uid || null]);
          saved = {...inserted, category_name: categoryName};
        } else {
          const [updated] = await tx.unsafe(`UPDATE ${model(user, 'sparepart')}
            SET name=$2, name_key=$3, code=$4, description=$5, is_mandatory=$6, stock=$7, min_stock=$8,
                alert_enabled=$9, category_id=$10::uuid, updated_by_id=$11, updated_at=now()
            WHERE id=$1 RETURNING *`,
            [partId, name, nameKey, code, description, mandatory, stock, minStock, alertEnabled, categoryId, uid || null]);
          saved = {...updated, category_name: categoryName};
        }
      } catch (error) {
        if (error?.code === '23505') {
          check(false, 'Ya existe un repuesto con ese nombre en el inventario.');
        }
        throw error;
      }

      if (created && stock !== null) {
        await tx.unsafe(`INSERT INTO ${model(user, 'sparepartmovement')}
          (spare_part_id, movement_type, delta, stock_after, note, actor_id, created_at)
          VALUES ($1, 'initial', $2, $3, 'Stock inicial', $4, now())`,
          [saved.id, stock, stock, uid || null]);
      } else if (!created && stock !== previousStock) {
        if (stock === null) {
          await tx.unsafe(`INSERT INTO ${model(user, 'sparepartmovement')}
            (spare_part_id, movement_type, delta, stock_after, note, actor_id, created_at)
            VALUES ($1, 'adjust', $2, NULL, 'Control de stock desactivado', $3, now())`,
            [saved.id, -(previousStock || 0), uid || null]);
        } else {
          const delta = stock - (previousStock || 0);
          const note = previousStock === null ? 'Stock inicial activado' : 'Edición manual de stock';
          await tx.unsafe(`INSERT INTO ${model(user, 'sparepartmovement')}
            (spare_part_id, movement_type, delta, stock_after, note, actor_id, created_at)
            VALUES ($1, 'adjust', $2, $3, $4, $5, now())`,
            [saved.id, delta, stock, note, uid || null]);
        }
      }

      await syncLowStockAlerts(user, [saved], tx);
      return {part: serializePart(saved), summary: await summary(user, tx)};
    });
  }

  async function adjust(user, uid, rawPartId, data = {}) {
    check(user.role === 'administrator', 'Solo los administradores pueden ajustar el stock de repuestos.', 403);
    check(await hasTables(user), 'El inventario de repuestos aún no está habilitado en este espacio.', 503);
    const partId = parsePositiveInt(rawPartId, 'Repuesto');
    const mode = data.mode;
    check(mode === 'restock' || mode === 'set', 'Indica si deseas reponer o fijar un stock exacto.');
    const amount = parseOptionalInt(data.amount, 'cantidad');
    check(amount !== null, 'Indica una cantidad válida.');
    check(mode !== 'restock' || amount >= 1, 'La cantidad a reponer debe ser al menos 1.');
    check(amount <= MAX_PART_QUANTITY * 10, 'La cantidad indicada es demasiado alta.');
    const note = cleanText(data.note, 255, 'note', '');

    return db.begin(async tx => {
      const rows = await tx.unsafe(`SELECT s.*, coalesce(c.name, '') AS category_name
        FROM ${model(user, 'sparepart')} s
        LEFT JOIN ${model(user, 'buttoncategory')} c ON c.id=s.category_id
        WHERE s.id=$1 FOR UPDATE OF s`, [partId]);
      check(rows.length, 'El repuesto seleccionado no existe.', 404);
      const part = rows[0];
      check(part.stock !== null && part.stock !== undefined,
        'Este repuesto no obligatorio no lleva control de stock. Edítalo si deseas activar el control de unidades.');
      const previous = Number(part.stock);
      const newStock = mode === 'restock' ? (previous + amount) : amount;
      check(newStock <= MAX_PART_QUANTITY * 10, 'El stock resultante supera el máximo permitido.');
      const delta = newStock - previous;
      part.stock = newStock;
      await tx.unsafe(`UPDATE ${model(user, 'sparepart')} SET stock=$2, updated_by_id=$3, updated_at=now() WHERE id=$1`,
        [part.id, newStock, uid || null]);
      if (delta !== 0) {
        const movementType = mode === 'restock' ? 'restock' : 'adjust';
        const fallbackNote = mode === 'restock' ? 'Reposición de inventario' : 'Ajuste de stock';
        await tx.unsafe(`INSERT INTO ${model(user, 'sparepartmovement')}
          (spare_part_id, movement_type, delta, stock_after, note, actor_id, created_at)
          VALUES ($1, $2, $3, $4, $5, $6, now())`,
          [part.id, movementType, delta, newStock, note || fallbackNote, uid || null]);
      }
      await syncLowStockAlerts(user, [part], tx);
      return {part: serializePart(part), summary: await summary(user, tx)};
    });
  }

  async function movements(user, rawPartId) {
    check(user.role === 'administrator', 'Solo los administradores pueden consultar el historial de movimientos.', 403);
    check(await hasTables(user), 'El inventario de repuestos aún no está habilitado en este espacio.', 503);
    const partId = parsePositiveInt(rawPartId, 'Repuesto');
    const [part] = await q(`SELECT s.*, coalesce(c.name, '') AS category_name
      FROM ${model(user, 'sparepart')} s
      LEFT JOIN ${model(user, 'buttoncategory')} c ON c.id=s.category_id
      WHERE s.id=$1`, [partId]);
    check(part, 'El repuesto seleccionado no existe.', 404);
    const rows = await q(`SELECT m.id, m.movement_type, m.delta, m.stock_after, m.note, m.created_at::text AS created_at,
        u.username, u.first_name, u.last_name
      FROM ${model(user, 'sparepartmovement')} m
      LEFT JOIN ${table(tenant(user), 'auth_user')} u ON u.id=m.actor_id
      WHERE m.spare_part_id=$1 ORDER BY m.created_at DESC, m.id DESC LIMIT 50`, [partId]);
    return {
      part: serializePart(part),
      movements: rows.map(row => {
        const actorName = row.username
          ? ([row.first_name, row.last_name].filter(Boolean).join(' ') || row.username)
          : '';
        return {
          id: Number(row.id),
          type: row.movement_type,
          type_label: MOVEMENT_LABELS[row.movement_type] || row.movement_type,
          delta: Number(row.delta),
          stock_after: row.stock_after === null || row.stock_after === undefined ? null : Number(row.stock_after),
          note: row.note || '',
          actor: actorName,
          created_at: row.created_at,
        };
      }),
    };
  }

  return {
    list,
    manage,
    adjust,
    movements,
    parseUsedParts,
    validateAvailability,
    applyUsage,
    confirmUsage,
    appliedUsageForRepair,
    reservedUsageForSubmissions,
    reservedUsageForRepairs,
    restoreUsage,
    hasTables,
    hasUsedPartsColumn,
  };
}
