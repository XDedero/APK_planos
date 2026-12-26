/* FK-safe removal helpers for Django-managed tenant schemas (no ON DELETE CASCADE/SET NULL in Postgres DDL). */
export async function deleteNotificationsSafe(tx, table, tenantSchema, whereSql, args = [], { returning = '', alias = '' } = {}) {
  const notices = table(tenantSchema, 'mobileApp_maintenancenotification');
  const tblRef = alias ? `${notices} ${alias}` : notices;
  const idRef = alias ? `${alias}.id` : 'id';
  const pushRows = await tx.unsafe(
    "SELECT 1 FROM information_schema.tables WHERE table_schema=$1 AND table_name='mobileApp_devicepushdelivery'",
    [tenantSchema],
  );
  if (pushRows?.length) {
    await tx.unsafe(
      `DELETE FROM ${table(tenantSchema, 'mobileApp_devicepushdelivery')}
       WHERE notification_id IN (SELECT ${idRef} FROM ${tblRef} WHERE ${whereSql})`,
      args,
    );
  }
  const replyColRows = await tx.unsafe(
    "SELECT 1 FROM information_schema.columns WHERE table_schema=$1 AND table_name='mobileApp_maintenancenotification' AND column_name='reply_to_id'",
    [tenantSchema],
  );
  if (replyColRows?.length) {
    await tx.unsafe(
      `UPDATE ${notices} SET reply_to_id=NULL
       WHERE reply_to_id IN (SELECT ${idRef} FROM ${tblRef} WHERE ${whereSql})`,
      args,
    );
  }
  return tx.unsafe(`DELETE FROM ${tblRef} WHERE ${whereSql}${returning ? ' RETURNING ' + returning : ''}`, args);
}

export async function purgeTenantPlan(tx, table, tenantSchema, { projectKey, source } = {}) {
  const key = String(projectKey || '').trim();
  const origin = String(source || '').trim();
  if (!key && !origin) return;

  const hasTable = async (tbl) => {
    const rows = await tx.unsafe(
      'SELECT 1 FROM information_schema.tables WHERE table_schema=$1 AND table_name=$2',
      [tenantSchema, tbl],
    );
    return Boolean(rows?.length);
  };
  const hasColumn = async (tbl, col) => {
    const rows = await tx.unsafe(
      'SELECT 1 FROM information_schema.columns WHERE table_schema=$1 AND table_name=$2 AND column_name=$3',
      [tenantSchema, tbl, col],
    );
    return Boolean(rows?.length);
  };

  let maintKeys = [];
  if (await hasTable('mobileApp_pdfplan')) {
    const matched = await tx.unsafe(
      `SELECT id FROM ${table(tenantSchema, 'mobileApp_pdfplan')}
       WHERE ($1 <> '' AND cloud_key=$1) OR ($2 <> '' AND cloud_origin=$2)`,
      [key, origin],
    );
    const rootIds = [...new Set((matched || []).map(r => r.id).filter(v => v != null))];
    if (rootIds.length) {
      const expanded = await tx.unsafe(
        `SELECT id FROM ${table(tenantSchema, 'mobileApp_pdfplan')}
         WHERE id = ANY($1::bigint[]) OR draft_of_id = ANY($1::bigint[])`,
        [rootIds],
      );
      const allPlanIds = [...new Set((expanded?.length ? expanded.map(r => r.id) : rootIds).filter(v => v != null))];
      if (await hasTable('mobileApp_pdfmarker')) {
        const mkRows = await tx.unsafe(
          `SELECT DISTINCT maintenance_key::text AS mk
           FROM ${table(tenantSchema, 'mobileApp_pdfmarker')}
           WHERE plan_id = ANY($1::bigint[]) AND maintenance_key IS NOT NULL`,
          [allPlanIds],
        );
        maintKeys = [...new Set((mkRows || []).map(r => r.mk).filter(Boolean))];
        await tx.unsafe(
          `DELETE FROM ${table(tenantSchema, 'mobileApp_pdfmarker')} WHERE plan_id = ANY($1::bigint[])`,
          [allPlanIds],
        );
      }
      if (await hasTable('mobileApp_savedproject')) {
        await tx.unsafe(
          `DELETE FROM ${table(tenantSchema, 'mobileApp_savedproject')} WHERE pdf_plan_id = ANY($1::bigint[])`,
          [allPlanIds],
        );
      }
      if (await hasTable('mobileApp_liveplanstate')) {
        await tx.unsafe(
          `DELETE FROM ${table(tenantSchema, 'mobileApp_liveplanstate')} WHERE pdf_plan_id = ANY($1::bigint[])`,
          [allPlanIds],
        );
      }
      if (await hasTable('mobileApp_planrole_pdf_plans')) {
        await tx.unsafe(
          `DELETE FROM ${table(tenantSchema, 'mobileApp_planrole_pdf_plans')} WHERE pdfplan_id = ANY($1::bigint[])`,
          [allPlanIds],
        );
      }
      await tx.unsafe(
        `DELETE FROM ${table(tenantSchema, 'mobileApp_pdfplan')} WHERE id = ANY($1::bigint[]) AND draft_of_id IS NOT NULL`,
        [allPlanIds],
      );
      await tx.unsafe(
        `DELETE FROM ${table(tenantSchema, 'mobileApp_pdfplan')} WHERE id = ANY($1::bigint[])`,
        [allPlanIds],
      );
    }
  }

  if (key && await hasTable('mobileApp_planeditgrant')) {
    await tx.unsafe(
      `DELETE FROM ${table(tenantSchema, 'mobileApp_planeditgrant')} WHERE cloud_key=$1`,
      [key],
    );
  }

  const hasNotif = await hasTable('mobileApp_maintenancenotification');
  const hasRepair = await hasTable('mobileApp_defectrepair');
  const hasLatest = await hasTable('mobileApp_latestmaintenance');

  if (hasNotif && maintKeys.length) {
    await deleteNotificationsSafe(tx, table, tenantSchema, 'maintenance_key = ANY($1::uuid[])', [maintKeys]);
  }

  if (hasRepair) {
    let repairWhere = '';
    let repairArgs = [];
    if (maintKeys.length && key) {
      repairWhere = 'maintenance_key = ANY($1::uuid[]) OR plan_key=$2';
      repairArgs = [maintKeys, key];
    } else if (maintKeys.length) {
      repairWhere = 'maintenance_key = ANY($1::uuid[])';
      repairArgs = [maintKeys];
    } else if (key) {
      repairWhere = 'plan_key=$1';
      repairArgs = [key];
    }
    if (repairWhere) {
      if (hasNotif && await hasColumn('mobileApp_maintenancenotification', 'repair_id')) {
        await deleteNotificationsSafe(
          tx,
          table,
          tenantSchema,
          `repair_id IN (SELECT id FROM ${table(tenantSchema, 'mobileApp_defectrepair')} WHERE ${repairWhere})`,
          repairArgs,
        );
      }
      if (await hasTable('mobileApp_repairevidence')) {
        await tx.unsafe(
          `UPDATE ${table(tenantSchema, 'mobileApp_repairevidence')}
           SET repair_id=NULL
           WHERE repair_id IN (SELECT id FROM ${table(tenantSchema, 'mobileApp_defectrepair')} WHERE ${repairWhere})`,
          repairArgs,
        );
      }
      if (await hasTable('mobileApp_maintenancepartusage')) {
        await tx.unsafe(
          `UPDATE ${table(tenantSchema, 'mobileApp_maintenancepartusage')}
           SET repair_id=NULL
           WHERE repair_id IN (SELECT id FROM ${table(tenantSchema, 'mobileApp_defectrepair')} WHERE ${repairWhere})`,
          repairArgs,
        );
      }
      await tx.unsafe(
        `DELETE FROM ${table(tenantSchema, 'mobileApp_defectrepair')} WHERE ${repairWhere}`,
        repairArgs,
      );
    }
  }

  if (hasLatest && maintKeys.length) {
    await tx.unsafe(
      `DELETE FROM ${table(tenantSchema, 'mobileApp_latestmaintenance')} WHERE maintenance_key = ANY($1::uuid[])`,
      [maintKeys],
    );
  }

  if (await hasTable('mobileApp_deletedplanrecord')) {
    await tx.unsafe(
      `DELETE FROM ${table(tenantSchema, 'mobileApp_deletedplanrecord')}
       WHERE ($1 <> '' AND cloud_key=$1) OR ($2 <> '' AND cloud_origin=$2)`,
      [key, origin],
    );
  }
}
