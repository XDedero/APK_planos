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

export async function purgeTenantPlan(tx, table, tenantSchema, { projectKey, source, planName = '', user = null, spareParts = null } = {}) {
  const key = String(projectKey || '').trim();
  const origin = String(source || '').trim();
  const extraName = String(planName || '').trim();
  if (!key && !origin && !extraName) return;

  const uuidRe = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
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
  const planNames = new Set(extraName ? [extraName] : []);
  const markerRepairIds = new Set();
  const hasPdfPlan = await hasTable('mobileApp_pdfplan');
  const hasPdfMarker = hasPdfPlan && await hasTable('mobileApp_pdfmarker');

  if (hasPdfPlan && (key || origin)) {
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
      const nameRows = await tx.unsafe(
        `SELECT DISTINCT name FROM ${table(tenantSchema, 'mobileApp_pdfplan')}
         WHERE id = ANY($1::bigint[]) AND draft_of_id IS NULL`,
        [allPlanIds],
      );
      for (const row of (nameRows || [])) {
        const cleaned = String(row?.name || '').trim();
        if (cleaned) planNames.add(cleaned);
      }
      if (hasPdfMarker) {
        const mkRows = await tx.unsafe(
          `SELECT DISTINCT maintenance_key::text AS mk
           FROM ${table(tenantSchema, 'mobileApp_pdfmarker')}
           WHERE plan_id = ANY($1::bigint[]) AND maintenance_key IS NOT NULL`,
          [allPlanIds],
        );
        maintKeys = [...new Set((mkRows || []).map(r => r.mk).filter(Boolean))];
        if (await hasColumn('mobileApp_pdfmarker', 'maintenance_defects')) {
          const defectRows = await tx.unsafe(
            `SELECT maintenance_defects FROM ${table(tenantSchema, 'mobileApp_pdfmarker')}
             WHERE plan_id = ANY($1::bigint[]) AND maintenance_defects IS NOT NULL`,
            [allPlanIds],
          );
          for (const row of (defectRows || [])) {
            const list = Array.isArray(row?.maintenance_defects) ? row.maintenance_defects : [];
            for (const entry of list) {
              const rid = entry?.repair_id ? String(entry.repair_id).trim() : '';
              if (rid && uuidRe.test(rid)) markerRepairIds.add(rid);
            }
          }
        }
        await tx.unsafe(
          `DELETE FROM ${table(tenantSchema, 'mobileApp_pdfmarker')} WHERE plan_id = ANY($1::bigint[])`,
          [allPlanIds],
        );
      }
      if (await hasTable('mobileApp_projectsyncreceipt')) {
        await tx.unsafe(
          `DELETE FROM ${table(tenantSchema, 'mobileApp_projectsyncreceipt')} WHERE kind='pdf' AND plan_id = ANY($1::bigint[])`,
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

  let orphanKey = key;
  if (key && hasPdfPlan) {
    const remaining = await tx.unsafe(
      `SELECT 1 FROM ${table(tenantSchema, 'mobileApp_pdfplan')} WHERE cloud_key=$1 LIMIT 1`,
      [key],
    );
    if (remaining?.length) orphanKey = '';
  }

  let orphanPlanNames = [...planNames];
  if (orphanPlanNames.length && hasPdfPlan) {
    const stillNamed = await tx.unsafe(
      `SELECT DISTINCT name FROM ${table(tenantSchema, 'mobileApp_pdfplan')}
       WHERE draft_of_id IS NULL AND name = ANY($1::text[])`,
      [orphanPlanNames],
    );
    const liveNames = new Set((stillNamed || []).map(r => String(r?.name || '').trim()).filter(Boolean));
    orphanPlanNames = orphanPlanNames.filter(name => !liveNames.has(name));
  }

  const filterOrphanMaintKeys = async (candidates) => {
    const uniq = [...new Set((candidates || []).map(k => String(k || '').trim()).filter(k => k && uuidRe.test(k)))];
    if (!uniq.length) return [];
    if (!hasPdfMarker) return uniq;
    const stillUsed = await tx.unsafe(
      `SELECT DISTINCT b.maintenance_key::text AS mk
       FROM ${table(tenantSchema, 'mobileApp_pdfmarker')} b
       JOIN ${table(tenantSchema, 'mobileApp_pdfplan')} p ON p.id=b.plan_id
       WHERE p.draft_of_id IS NULL AND b.maintenance_key = ANY($1::uuid[])`,
      [uniq],
    );
    const usedSet = new Set((stillUsed || []).map(r => r?.mk).filter(Boolean));
    return uniq.filter(k => !usedSet.has(k));
  };

  let orphanMaintKeys = await filterOrphanMaintKeys(maintKeys);

  if (orphanKey && await hasTable('mobileApp_planeditgrant')) {
    await tx.unsafe(
      `DELETE FROM ${table(tenantSchema, 'mobileApp_planeditgrant')} WHERE cloud_key=$1`,
      [orphanKey],
    );
  }

  const hasNotif = await hasTable('mobileApp_maintenancenotification');
  const hasRepair = await hasTable('mobileApp_defectrepair');
  const hasSub = await hasTable('mobileApp_maintenancesubmission');
  const hasPartUsage = await hasTable('mobileApp_maintenancepartusage');
  const hasResolved = await hasTable('mobileApp_resolveddefect');
  const hasLatest = await hasTable('mobileApp_latestmaintenance');
  const hasEvidence = await hasTable('mobileApp_repairevidence');
  const hasInboxState = await hasTable('mobileApp_maintenanceinboxstate');

  const affectedRecipients = new Set();
  const trackRecipients = (rows) => {
    for (const row of (rows || [])) {
      if (row?.recipient_id != null) affectedRecipients.add(String(row.recipient_id));
    }
  };

  // Discover repairs and submissions to expand orphan maintenance keys safely.
  let repairWhere = '';
  let repairArgs = [];
  const repairClauses = [];
  if (orphanMaintKeys.length) {
    repairArgs.push(orphanMaintKeys);
    repairClauses.push(`maintenance_key = ANY($${repairArgs.length}::uuid[])`);
  }
  if (orphanKey) {
    repairArgs.push(orphanKey);
    repairClauses.push(`plan_key=$${repairArgs.length}`);
  }
  if (markerRepairIds.size) {
    repairArgs.push([...markerRepairIds]);
    repairClauses.push(`id = ANY($${repairArgs.length}::uuid[])`);
  }
  if (orphanPlanNames.length) {
    repairArgs.push(orphanPlanNames);
    repairClauses.push(`plan_name = ANY($${repairArgs.length}::text[])`);
  }
  if (repairClauses.length) repairWhere = repairClauses.join(' OR ');

  let repairRows = [];
  if (hasRepair && repairWhere) {
    repairRows = await tx.unsafe(
      `SELECT id::text AS id, maintenance_key::text AS maintenance_key, assignee_id, assigned_by_id
       FROM ${table(tenantSchema, 'mobileApp_defectrepair')} WHERE ${repairWhere}`,
      repairArgs,
    ) || [];
    if (repairRows.length) {
      orphanMaintKeys = await filterOrphanMaintKeys([
        ...orphanMaintKeys,
        ...repairRows.map(r => r?.maintenance_key),
      ]);
    }
  }

  let subRows = [];
  if (hasSub) {
    const subClauses = [];
    const subArgs = [];
    if (orphanMaintKeys.length) {
      subArgs.push(orphanMaintKeys);
      subClauses.push(`maintenance_key = ANY($${subArgs.length}::uuid[])`);
    }
    if (orphanPlanNames.length) {
      subArgs.push(orphanPlanNames);
      const nameParam = `$${subArgs.length}::text[]`;
      if (hasPdfMarker) {
        subClauses.push(
          `(plan_name = ANY(${nameParam}) AND NOT EXISTS (
             SELECT 1 FROM ${table(tenantSchema, 'mobileApp_pdfmarker')} b
             JOIN ${table(tenantSchema, 'mobileApp_pdfplan')} p ON p.id=b.plan_id
             WHERE p.draft_of_id IS NULL AND b.maintenance_key=${table(tenantSchema, 'mobileApp_maintenancesubmission')}.maintenance_key
           ))`,
        );
      } else {
        subClauses.push(`plan_name = ANY(${nameParam})`);
      }
    }
    if (subClauses.length) {
      subRows = await tx.unsafe(
        `SELECT id, maintenance_key::text AS maintenance_key, status, submitted_by_id, button_name, drive_images
         FROM ${table(tenantSchema, 'mobileApp_maintenancesubmission')} WHERE ${subClauses.join(' OR ')}`,
        subArgs,
      ) || [];
      if (subRows.length) {
        orphanMaintKeys = await filterOrphanMaintKeys([
          ...orphanMaintKeys,
          ...subRows.map(r => r?.maintenance_key),
        ]);
      }
    }
  }

  if (hasNotif && orphanMaintKeys.length) {
    trackRecipients(
      await deleteNotificationsSafe(tx, table, tenantSchema, 'maintenance_key = ANY($1::uuid[])', [orphanMaintKeys], { returning: 'recipient_id' }),
    );
  }

  if (hasRepair && repairWhere) {
    if (hasNotif && await hasColumn('mobileApp_maintenancenotification', 'repair_id')) {
      trackRecipients(
        await deleteNotificationsSafe(
          tx,
          table,
          tenantSchema,
          `repair_id IN (SELECT id FROM ${table(tenantSchema, 'mobileApp_defectrepair')} WHERE ${repairWhere})`,
          repairArgs,
          { returning: 'recipient_id' },
        ),
      );
    }
    for (const r of repairRows) {
      if (r?.assignee_id != null) affectedRecipients.add(String(r.assignee_id));
      if (r?.assigned_by_id != null) affectedRecipients.add(String(r.assigned_by_id));
    }
    if (hasEvidence) {
      await tx.unsafe(
        `UPDATE ${table(tenantSchema, 'mobileApp_repairevidence')}
         SET repair_id=NULL, cleanup_after=now()
         WHERE repair_id IN (SELECT id FROM ${table(tenantSchema, 'mobileApp_defectrepair')} WHERE ${repairWhere})`,
        repairArgs,
      );
    }
    if (hasPartUsage) {
      await tx.unsafe(
        `DELETE FROM ${table(tenantSchema, 'mobileApp_maintenancepartusage')}
         WHERE repair_id IN (SELECT id FROM ${table(tenantSchema, 'mobileApp_defectrepair')} WHERE ${repairWhere})`,
        repairArgs,
      );
    }
    if (hasResolved) {
      await tx.unsafe(
        `DELETE FROM ${table(tenantSchema, 'mobileApp_resolveddefect')}
         WHERE id IN (SELECT id FROM ${table(tenantSchema, 'mobileApp_defectrepair')} WHERE ${repairWhere})`,
        repairArgs,
      );
    }
    await tx.unsafe(
      `DELETE FROM ${table(tenantSchema, 'mobileApp_defectrepair')} WHERE ${repairWhere}`,
      repairArgs,
    );
  }

  if (hasSub && subRows.length) {
    for (const sub of subRows) {
      if (hasNotif) {
        trackRecipients(
          await deleteNotificationsSafe(tx, table, tenantSchema, 'review_report_id=$1', [sub.id], { returning: 'recipient_id' }),
        );
      }
      if (sub?.submitted_by_id != null) affectedRecipients.add(String(sub.submitted_by_id));
      if (spareParts && user) {
        if (sub.status === 'uploading') {
          await spareParts.restoreUsage(user, null, {
            submissionId: sub.id,
            note: `Devolución de mantención: ${sub.button_name || ''}`.trim(),
          }, tx);
        } else if (sub.status === 'pending') {
          await spareParts.confirmUsage(user, { submissionId: sub.id }, tx);
        }
      }
      if (hasPartUsage) {
        await tx.unsafe(
          `DELETE FROM ${table(tenantSchema, 'mobileApp_maintenancepartusage')} WHERE submission_id=$1`,
          [sub.id],
        );
      }
      const hasImages = Array.isArray(sub.drive_images) && sub.drive_images.length > 0;
      if (hasImages) {
        await tx.unsafe(
          `UPDATE ${table(tenantSchema, 'mobileApp_maintenancesubmission')}
           SET status='cleanup', submitted_by_id=NULL, title='', description='', plan_name='', button_name='', responsible_name=''
           WHERE id=$1`,
          [sub.id],
        );
      } else {
        await tx.unsafe(
          `DELETE FROM ${table(tenantSchema, 'mobileApp_maintenancesubmission')} WHERE id=$1`,
          [sub.id],
        );
      }
    }
  }

  if (hasPartUsage && orphanMaintKeys.length) {
    await tx.unsafe(
      `DELETE FROM ${table(tenantSchema, 'mobileApp_maintenancepartusage')} WHERE maintenance_key = ANY($1::uuid[])`,
      [orphanMaintKeys],
    );
  }

  if (hasNotif && orphanPlanNames.length) {
    trackRecipients(
      await deleteNotificationsSafe(
        tx, table, tenantSchema,
        "plan_name = ANY($1::text[]) AND kind <> 'low_stock'",
        [orphanPlanNames],
        { returning: 'recipient_id' },
      ),
    );
  }

  if (hasLatest && orphanMaintKeys.length) {
    await tx.unsafe(
      `DELETE FROM ${table(tenantSchema, 'mobileApp_latestmaintenance')} WHERE maintenance_key = ANY($1::uuid[])`,
      [orphanMaintKeys],
    );
  }

  if (hasInboxState && affectedRecipients.size) {
    for (const uid of affectedRecipients) {
      await tx.unsafe(
        `INSERT INTO ${table(tenantSchema, 'mobileApp_maintenanceinboxstate')}(user_id, revision)
         VALUES ($1, $2) ON CONFLICT (user_id) DO UPDATE SET revision=EXCLUDED.revision`,
        [uid, crypto.randomUUID()],
      );
    }
  }

  if (await hasTable('mobileApp_deletedplanrecord')) {
    await tx.unsafe(
      `DELETE FROM ${table(tenantSchema, 'mobileApp_deletedplanrecord')}
       WHERE ($1 <> '' AND cloud_key=$1) OR ($2 <> '' AND cloud_origin=$2)`,
      [key, origin],
    );
  }
}
