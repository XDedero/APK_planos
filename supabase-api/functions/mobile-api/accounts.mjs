/** Account administration uses the same identities as sign-in. */
import {deleteNotificationsSafe} from './tenant_cleanup.mjs';

export function createAccountAdministration({db, table, central, tenant, legacy, rut, passwordValid, passwordHash, requireValue}) {
  const roles = ['administrator', 'worker', 'viewer'];

  async function lockNamespace(sql) {
    await sql.unsafe(`SELECT id FROM ${central('company')} WHERE id=$1 FOR UPDATE`, [legacy]);
  }

  async function requireAvailableRut(sql, normalized, account = {}) {
    const [body, digit] = normalized.split('-');
    const dotted = body.replace(/\B(?=(\d{3})+(?!\d))/g, '.');
    const used = await sql.unsafe(`SELECT 1 FROM ${central('companyaccount')} WHERE rut=$1 AND id::text IS DISTINCT FROM $2
      UNION ALL SELECT 1 FROM ${central('companyadminsetup')} WHERE rut=$1 AND company_id::text IS DISTINCT FROM $3
      UNION ALL SELECT 1 FROM ${central('userprofile')} WHERE rut=$1 AND user_id::text IS DISTINCT FROM $4
      UNION ALL SELECT 1 FROM app_identity.accounts WHERE rut=$1 AND id::text IS DISTINCT FROM $5
      UNION ALL SELECT 1 FROM ${table(tenant({company_id:legacy}), 'auth_user')}
        WHERE is_active AND upper(username) IN ($6,$7,$8,$9) AND id::text IS DISTINCT FROM $4`,
      [normalized, account.source === 'member' ? account.key : null,
        account.source === 'owner' ? account.key : null, account.source === 'legacy' ? account.key : null,
        account.cloud_id || null, normalized, body + digit, dotted + '-' + digit, dotted + digit]);
    requireValue(!used.length, 'Ya existe un usuario con ese RUT.', 409);
  }

  function accounts(sql, actor) {
    if (actor.company_id !== legacy) {
      return sql.unsafe(`SELECT 'owner' AS source, company_id::text AS key, 'company_owner' AS username,
        first_name,last_name,rut,'administrator' AS role,true AS primary_administrator,true AS can_delete_plans,false AS rut_is_test,NULL AS cloud_id
        FROM ${central('companyadminsetup')} WHERE company_id=$1
        UNION ALL SELECT 'member',a.id::text,'company_member_'||a.id,a.first_name,a.last_name,a.rut,a.role,false,
        COALESCE((to_jsonb(a)->>'can_delete_plans')::boolean,false),false,NULL
        FROM ${central('companyaccount')} a WHERE a.company_id=$1 ORDER BY first_name,last_name,key`, [actor.company_id]);
    }
    const users = table(tenant(actor), 'auth_user');
    const profiles = central('userprofile');
    return sql.unsafe(`SELECT 'legacy' AS source, u.id::text AS key, u.username,
        coalesce(a.first_name,u.first_name) AS first_name,coalesce(a.last_name,u.last_name) AS last_name,
        coalesce(a.rut,p.rut,'') AS rut,coalesce(a.role,p.role,CASE WHEN u.is_staff THEN 'administrator' ELSE 'worker' END) AS role,
        coalesce(p.is_primary_administrator,false) AS primary_administrator,
        (coalesce(p.is_primary_administrator,false) OR coalesce((to_jsonb(p)->>'can_delete_plans')::boolean,false)) AS can_delete_plans,
        coalesce(p.rut_is_test,false) AS rut_is_test,p.cloud_id
      FROM ${users} u LEFT JOIN ${profiles} p ON p.user_id=u.id
      LEFT JOIN app_identity.accounts a ON a.id=p.cloud_id
      WHERE u.is_active AND (p.cloud_id IS NULL OR a.is_active)
      UNION ALL SELECT 'shared',a.id::text,a.username,a.first_name,a.last_name,a.rut,a.role,false,false,false,a.id
      FROM app_identity.accounts a WHERE a.is_active AND NOT EXISTS
        (SELECT FROM ${profiles} p JOIN ${users} u ON u.id=p.user_id WHERE p.cloud_id=a.id AND u.is_active)
      ORDER BY first_name,last_name,key`);
  }

  function accountData(actor, account) {
    const {source, key, cloud_id, cloud_revision, ...fields} = account;
    const name = `${fields.first_name} ${fields.last_name}`.trim() || fields.username;
    const id = `${source}:${key}`;
    return {...fields, can_delete_plans: Boolean(fields.primary_administrator || fields.can_delete_plans),
      id, name, display_name:name, is_active:true, administrator:fields.role === 'administrator',
      can_edit:!!actor.primary_administrator, can_delete:!!actor.primary_administrator && !fields.primary_administrator && id !== actor.principal_id};
  }

  async function list(actor) {
    return (await accounts(db, actor)).map(account => accountData(actor, account));
  }

  function name(value, label) {
    requireValue(typeof value === 'string', `Ingresa un ${label} válido.`);
    const normalized = value.trim().replace(/\s+/g, ' ');
    requireValue(normalized.length <= 150 && /\p{L}/u.test(normalized) && /^[\p{L} '’\-]+$/u.test(normalized),
      `Ingresa un ${label} válido de hasta 150 caracteres.`);
    return normalized;
  }

  async function syncMirror(sql, actor, account, fields, hash) {
    const schema = tenant(actor);
    const users = table(schema, 'auth_user');
    const profiles = table(schema, 'mobileApp_userprofile');
    const grants = table(schema, 'auth_user_user_permissions');
    if (!fields) {
      const [row] = await sql.unsafe(`UPDATE ${users} SET is_active=false,is_staff=false,is_superuser=false,password='!'
        WHERE username=$1 RETURNING id`, [account.username]);
      if (row) await sql.unsafe(`DELETE FROM ${profiles} WHERE user_id=$1`, [row.id]);
      return;
    }
    const administrator = fields.role === 'administrator';
    const [row] = await sql.unsafe(`UPDATE ${users} SET first_name=$2,last_name=$3,is_staff=$4,
      is_superuser=is_superuser AND $4,password=coalesce($5,password) WHERE username=$1 AND is_active RETURNING id`,
    [account.username, fields.first_name, fields.last_name, administrator, hash]);
    if (!row) return;
    const [hasProfileCol] = await sql.unsafe("SELECT 1 FROM information_schema.columns WHERE table_schema=$1 AND table_name='mobileApp_userprofile' AND column_name='can_delete_plans'", [schema]);
    if (hasProfileCol) {
      await sql.unsafe(`INSERT INTO ${profiles} (user_id,rut,role,is_primary_administrator,can_delete_plans,cloud_id,cloud_revision,rut_is_test)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT (user_id) DO UPDATE SET rut=excluded.rut,role=excluded.role,
          can_delete_plans=excluded.can_delete_plans,rut_is_test=excluded.rut_is_test,cloud_revision=excluded.cloud_revision`,
      [row.id, fields.rut, fields.role, account.primary_administrator, Boolean(account.primary_administrator || fields.can_delete_plans), account.cloud_id, fields.cloud_revision || 0, fields.rut_is_test]);
    } else {
      await sql.unsafe(`INSERT INTO ${profiles} (user_id,rut,role,is_primary_administrator,cloud_id,cloud_revision,rut_is_test)
        VALUES ($1,$2,$3,$4,$5,$6,$7) ON CONFLICT (user_id) DO UPDATE SET rut=excluded.rut,role=excluded.role,
          rut_is_test=excluded.rut_is_test,cloud_revision=excluded.cloud_revision`,
      [row.id, fields.rut, fields.role, account.primary_administrator, account.cloud_id, fields.cloud_revision || 0, fields.rut_is_test]);
    }
    const permission = `SELECT p.id FROM ${table(schema, 'auth_permission')} p
      JOIN ${table(schema, 'django_content_type')} c ON c.id=p.content_type_id
      WHERE c.app_label='mobileApp' AND p.codename='administer_application'`;
    if (administrator) {
      await sql.unsafe(`INSERT INTO ${grants}(user_id,permission_id) SELECT $1,id FROM (${permission}) p ON CONFLICT DO NOTHING`, [row.id]);
    } else {
      await sql.unsafe(`DELETE FROM ${grants} WHERE user_id=$1 AND permission_id IN (${permission})`, [row.id]);
    }
    if (fields.role === 'viewer' && account.role !== 'viewer') {
      const [hasNotif] = await sql.unsafe(
        "SELECT 1 FROM information_schema.tables WHERE table_schema=$1 AND table_name='mobileApp_maintenancenotification'",
        [schema],
      );
      if (hasNotif) {
        const removed = await deleteNotificationsSafe(
          sql, table, schema,
          "recipient_id=$1 AND kind IN ('alert','reminder','retry') AND NOT button_deleted",
          [row.id],
          {returning: 'id'},
        );
        if (removed?.length) {
          const [hasInboxState] = await sql.unsafe(
            "SELECT 1 FROM information_schema.tables WHERE table_schema=$1 AND table_name='mobileApp_maintenanceinboxstate'",
            [schema],
          );
          if (hasInboxState) {
            await sql.unsafe(
              `INSERT INTO ${table(schema, 'mobileApp_maintenanceinboxstate')}(user_id, revision)
               VALUES ($1, gen_random_uuid())
               ON CONFLICT (user_id) DO UPDATE SET revision=EXCLUDED.revision`,
              [row.id],
            );
          }
        }
      }
    }
  }

  async function revokeSessions(sql, actor, account) {
    await sql.unsafe(`DELETE FROM app_mobile.sessions WHERE company_id=$1 AND
      ((source=$2 AND source_key=$3) OR (source='shared' AND source_key=$4))`,
    [actor.company_id, account.source, account.key, account.cloud_id]);
  }

  async function mutate(actor, value) {
    requireValue(actor.primary_administrator, 'Solo el administrador principal puede editar o eliminar usuarios.', 403);
    const action = value.action ?? 'update';
    requireValue(['update','delete'].includes(action) && typeof value.id === 'string', 'Selecciona un usuario y una acción válidos.');
    return db.begin(async tx => {
      await lockNamespace(tx);
      const directory = await accounts(tx, actor);
      requireValue(directory.some(account => `${account.source}:${account.key}` === actor.principal_id && account.primary_administrator),
        'La cuenta del administrador principal cambió. Inicia sesión nuevamente.', 403);
      const account = directory.find(account => `${account.source}:${account.key}` === value.id);
      requireValue(account, 'Usuario no encontrado en tu empresa.', 404);
      const own = value.id === actor.principal_id;
      if (action === 'delete') {
        requireValue(!own && !account.primary_administrator, 'No puedes eliminar la cuenta del administrador principal.');
        if (account.source === 'member') {
          await tx.unsafe(`DELETE FROM ${central('companyaccount')} WHERE id=$1 AND company_id=$2`, [account.key, actor.company_id]);
        } else if (account.cloud_id) {
          await tx.unsafe('UPDATE app_identity.accounts SET is_active=false,revision=revision+1 WHERE id=$1', [account.cloud_id]);
        }
        await syncMirror(tx, actor, account, null, null);
        await revokeSessions(tx, actor, account);
        return {deleted:true};
      }

      const first_name = value.first_name === undefined || value.first_name === account.first_name ? account.first_name : name(value.first_name, 'nombre');
      const last_name = value.last_name === undefined || value.last_name === account.last_name ? account.last_name : name(value.last_name, 'apellido');
      const normalized = rut(String(value.rut ?? account.rut));
      const role = value.role ?? account.role;
      requireValue(roles.includes(role), 'Selecciona un rol válido.');
      requireValue(!account.primary_administrator || role === 'administrator', 'El administrador principal debe conservar su rol de administrador.');
      let can_delete_plans = Boolean(account.primary_administrator || account.can_delete_plans);
      if (value.can_delete_plans !== undefined) {
        requireValue(typeof value.can_delete_plans === 'boolean', 'El permiso para eliminar planos no es válido.');
        requireValue(!account.primary_administrator || value.can_delete_plans, 'El administrador principal siempre conserva el permiso para eliminar planos.');
        if (!account.primary_administrator) can_delete_plans = value.can_delete_plans;
      }
      if (normalized !== account.rut) await requireAvailableRut(tx, normalized, account);
      const fields = {first_name, last_name, rut:normalized, role, can_delete_plans, rut_is_test:normalized === account.rut && account.rut_is_test};
      let hash = null;
      if (value.password !== undefined) {
        passwordValid(value.password, fields);
        hash = await passwordHash(value.password);
      }
      if (account.source === 'owner') {
        await tx.unsafe(`UPDATE ${central('companyadminsetup')} SET rut=$2,first_name=$3,last_name=$4,password_hash=coalesce($5,password_hash)
          WHERE company_id=$1`, [actor.company_id, normalized, first_name, last_name, hash]);
      } else if (account.source === 'member') {
        const [hasCompanyCol] = await tx.unsafe("SELECT 1 FROM information_schema.columns WHERE table_schema=$1 AND table_name='mobileApp_companyaccount' AND column_name='can_delete_plans'", [tenant({company_id:legacy})]);
        if (hasCompanyCol) {
          await tx.unsafe(`UPDATE ${central('companyaccount')} SET rut=$3,first_name=$4,last_name=$5,role=$6,can_delete_plans=$7,password_hash=coalesce($8,password_hash)
            WHERE id=$1 AND company_id=$2`, [account.key, actor.company_id, normalized, first_name, last_name, role, can_delete_plans, hash]);
        } else {
          await tx.unsafe(`UPDATE ${central('companyaccount')} SET rut=$3,first_name=$4,last_name=$5,role=$6,password_hash=coalesce($7,password_hash)
            WHERE id=$1 AND company_id=$2`, [account.key, actor.company_id, normalized, first_name, last_name, role, hash]);
        }
      } else if (account.cloud_id) {
        const [saved] = await tx.unsafe(`UPDATE app_identity.accounts SET rut=$2,first_name=$3,last_name=$4,role=$5,
          password_hash=coalesce($6,password_hash),revision=revision+1 WHERE id=$1 AND is_active RETURNING revision`,
        [account.cloud_id, normalized, first_name, last_name, role, hash]);
        requireValue(saved, 'La cuenta ya no está habilitada.', 409);
        fields.cloud_revision = saved.revision;
      }
      // Keep Django's user ID and stable username for projects, grants and history.
      await syncMirror(tx, actor, account, fields, actor.company_id === legacy ? hash : null);
      const requiresLogin = hash !== null || role !== account.role;
      if (requiresLogin) await revokeSessions(tx, actor, account);
      const result = {user:accountData(actor, {...account, ...fields}),
        message:requiresLogin ? 'Cambios guardados. El usuario debe volver a iniciar sesión.' : 'Usuario actualizado.'};
      if (own && requiresLogin) result.sign_in_again = true;
      if (own && !requiresLogin) result.own_profile = {first_name,last_name,rut:normalized};
      return result;
    });
  }

  return {list, mutate, lockNamespace, requireAvailableRut};
}
