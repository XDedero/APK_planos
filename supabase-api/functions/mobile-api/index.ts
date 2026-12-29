/** Private mobile protocol. All tenant and Drive authority is resolved here. */
import postgres from "postgres";
import { createPublications } from "./publications.mjs";
import { createInbox } from "./inbox.mjs";
import { createRepairs } from "./repairs.mjs";
import { createSpareParts } from "./spare_parts.mjs";
import { createAccountAdministration } from "./accounts.mjs";
import { createProjects } from "./projects.mjs";
import { computeSheetDelta, uint8ToBase64 } from "./xlsx_delta.mjs";

const db = postgres(Deno.env.get("MOBILE_DATABASE_URL") || Deno.env.get("SUPABASE_DB_URL") || "", {
  prepare: false, max: 2, idle_timeout: 20, connect_timeout: 12, ssl: "require",
});
const CENTRAL = "app_runtime";
const LEGACY = "25c4e566-ed01-47dd-8107-a715fcd125d2";
const encoder = new TextEncoder();
const q = (text: string, values: any[] = []) => db.unsafe(text, values);
const table = (schema: string, name: string) => {
  if (!/^[a-z_][a-z0-9_]*$/.test(schema) || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(name)) throw new Error("Invalid internal identifier");
  return `"${schema}"."${name}"`;
};
const tenant = (user: any) => user.company_id === LEGACY ? CENTRAL : "tenant_" + user.company_id.replaceAll("-", "");
const mirror = (user: any) => user.company_id === LEGACY ? "public" : tenant(user);
const central = (name: string) => table(CENTRAL, "mobileApp_" + name);
class PublicError extends Error { constructor(message: string, public status = 400) { super(message); } }
const requireValue = (condition: any, message: string, status = 400) => { if (!condition) throw new PublicError(message, status); };
const accountAdministration = createAccountAdministration({db,table,central,tenant,legacy:LEGACY,rut,passwordValid,passwordHash,requireValue});
async function digest(value: string) {
  return Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", encoder.encode(value)))).map(n => n.toString(16).padStart(2,"0")).join("");
}
function randomToken() { return Array.from(crypto.getRandomValues(new Uint8Array(32))).map(n=>n.toString(16).padStart(2,"0")).join(""); }
function rut(value: string) {
  const cleaned = value.trim().toUpperCase().replace(/[.\s]/g, "");
  const match = /^([1-9][0-9]{6,7})-?([0-9K])$/.exec(cleaned);
  requireValue(match, "Ingresa un RUT válido con su dígito verificador.");
  const [, body, digit] = match!;
  let sum = 0;
  [...body].reverse().forEach((c,i)=>sum+=Number(c)*(2+i%6));
  const check=11-sum%11;
  requireValue(digit===(check===11?"0":check===10?"K":String(check)),"El dígito verificador del RUT no coincide.");
  return `${body}-${digit}`;
}
async function passwordHash(password: string, salt = randomToken().slice(0, 24), iterations = 1200000) {
  const key = await crypto.subtle.importKey("raw",encoder.encode(password),"PBKDF2",false,["deriveBits"]);
  const bytes = new Uint8Array(await crypto.subtle.deriveBits({name:"PBKDF2",hash:"SHA-256",salt:encoder.encode(salt),iterations},key,256));
  return `pbkdf2_sha256$${iterations}$${salt}$${btoa(String.fromCharCode(...bytes))}`;
}
async function verifyPassword(password: string, hash: string) {
  const parts=hash.split("$");
  requireValue(parts.length===4 && parts[0]==="pbkdf2_sha256" && Number(parts[1])>=100000 && Number(parts[1])<=3000000,"Esta cuenta requiere revisar su formato de acceso antes de usar Android.",503);
  const actual=await passwordHash(password,parts[2],Number(parts[1]));
  let difference=actual.length^hash.length;
  for(let i=0;i<hash.length;i++) difference|=(actual.charCodeAt(i)||0)^hash.charCodeAt(i);
  return difference===0;
}
const companyCache=new Map<string,{value:any,expires:number}>();
const companyInflight=new Map<string,Promise<any>>();
async function company(companyId: string) {
  const cached=companyCache.get(companyId);
  if(cached && cached.expires>Date.now()) return cached.value;
  const inflight=companyInflight.get(companyId);
  if(inflight) return inflight;
  const promise=(async()=>{
    const rows=await q(`SELECT c.*, b.base_color,b.revision AS brand_revision,replace(encode(b.logo_png,'base64'),E'\n','') AS logo_base64
      FROM ${central("company")} c LEFT JOIN ${central("companybrand")} b ON b.company_id=c.id
      WHERE c.id=$1::uuid AND c.drive_ready AND c.status IN ('active','pending_storage')`,[companyId]);
    requireValue(rows.length===1,"La empresa no está habilitada.",403);
    const value=rows[0];
    companyCache.set(companyId,{value,expires:Date.now()+60_000});
    return value;
  })();
  companyInflight.set(companyId,promise);
  try { return await promise; }
  finally { if(companyInflight.get(companyId)===promise) companyInflight.delete(companyId); }
}
async function identity(source: string, key: string) {
  let rows: any[]=[];
  if(source==="owner") rows=await q(`SELECT company_id::text,rut,first_name,last_name,password_hash,'administrator' AS role,'company_owner' AS username,true AS primary_administrator,true AS can_delete_plans FROM ${central("companyadminsetup")} WHERE company_id=$1::uuid`,[key]);
  else if(source==="member") rows=await q(`SELECT a.company_id::text,a.rut,a.first_name,a.last_name,a.password_hash,a.role,'company_member_'||a.id AS username,false AS primary_administrator,COALESCE((to_jsonb(a)->>'can_delete_plans')::boolean,false) AS can_delete_plans FROM ${central("companyaccount")} a WHERE a.id=$1::bigint`,[key]);
  else if(source==="legacy") rows=await q(`SELECT $2::text AS company_id,p.rut,u.first_name,u.last_name,u.password AS password_hash,
      COALESCE(p.role,CASE WHEN u.is_staff THEN 'administrator' ELSE 'viewer' END) AS role,u.username,COALESCE(p.is_primary_administrator,false) AS primary_administrator,
      (COALESCE(p.is_primary_administrator,false) OR COALESCE((to_jsonb(p)->>'can_delete_plans')::boolean,false)) AS can_delete_plans,u.id AS tenant_user_id,p.cloud_id
      FROM ${table(CENTRAL,"auth_user")} u LEFT JOIN ${central("userprofile")} p ON p.user_id=u.id WHERE u.id=$1::bigint AND u.is_active`,[key,LEGACY]);
  else if(source==="shared") rows=await q(`SELECT $2::text AS company_id,rut,first_name,last_name,password_hash,role,username,false AS primary_administrator,false AS can_delete_plans FROM app_identity.accounts WHERE id=$1::uuid AND is_active`,[key,LEGACY]);
  requireValue(rows.length===1,"La cuenta ya no está habilitada.",401);
  const user:any=rows[0];
  if(source==="legacy" && user.cloud_id) {
    const shared=await q('SELECT rut,first_name,last_name,password_hash,role FROM app_identity.accounts WHERE id=$1::uuid AND is_active',[user.cloud_id]);
    requireValue(shared.length===1,"La cuenta ya no está habilitada.",401);
    Object.assign(user,shared[0]);
  }
  const brand=await company(user.company_id);
  user.company_name=brand.name;user.base_color=brand.base_color||"";user.brand_revision=brand.brand_revision||0;user.logo_base64=brand.logo_base64||"";
  user.principal_id=source+":"+key;
  user.source=source;user.source_key=key;
  return user;
}
async function lookup(identifier: string) {
  const input=identifier.trim();
  let normalized;
  try { normalized = rut(input); }
  catch (_) { throw new PublicError('Ingresa un RUT válido.',400); }
  let rows=await q(`SELECT company_id::text AS key FROM ${central("companyadminsetup")} WHERE rut=$1 AND company_id<>$2`,[normalized,LEGACY]);
  if(rows.length) return identity("owner",rows[0].key);
  rows=await q(`SELECT id::text AS key FROM ${central("companyaccount")} WHERE rut=$1`,[normalized]);
  if(rows.length) return identity("member",rows[0].key);
  rows=await q(`SELECT u.id::text AS key FROM ${table(CENTRAL,"auth_user")} u JOIN ${central("userprofile")} p ON p.user_id=u.id
    LEFT JOIN app_identity.accounts a ON a.id=p.cloud_id WHERE coalesce(a.rut,p.rut)=$1 AND u.is_active
    AND (p.cloud_id IS NULL OR a.is_active)`,[normalized]);
  if(rows.length) return identity("legacy",rows[0].key);
  rows=await q('SELECT id::text AS key FROM app_identity.accounts WHERE rut=$1 AND is_active',[normalized]);
  if(rows.length) return identity("shared",rows[0].key);
  throw new PublicError("Usuario o contraseña incorrectos, o cuenta inactiva.",401);
}
function publicUser(user:any) {
  const {password_hash,cloud_id,source,source_key,...allowed}=user;
  return allowed;
}
async function issueSession(user:any) {
  const token=randomToken(),refresh=randomToken();
  await q(`INSERT INTO app_mobile.sessions(id,token_hash,refresh_hash,source,source_key,company_id,credential_signature,expires_at,refresh_expires_at)
    VALUES($1::uuid,$2,$3,$4,$5,$6::uuid,$7,now()+interval '30 minutes',now()+interval '30 days')`,
    [crypto.randomUUID(),await digest(token),await digest(refresh),user.source,user.source_key,user.company_id,await digest(user.password_hash)]);
  return {user:publicUser(user),access_token:token,refresh_token:refresh,offline_until:Math.floor(Date.now()/1000)+86400};
}
async function authenticate(req:Request) {
  const token=req.headers.get("Authorization")?.replace(/^Bearer /,"")||"";
  requireValue(/^[a-f0-9]{64}$/.test(token),"Inicia sesión para continuar.",401);
  const tokenHash=await digest(token);
  const rows=await q(`SELECT s.id,s.token_hash,s.refresh_hash,s.source,s.source_key,s.company_id::text,s.credential_signature,s.expires_at,s.refresh_expires_at,
    CASE s.source
      WHEN 'owner' THEN o.company_id::text
      WHEN 'member' THEN m.company_id::text
      WHEN 'legacy' THEN CASE WHEN u.id IS NOT NULL AND (p.cloud_id IS NULL OR la.is_active) THEN $2::text END
      WHEN 'shared' THEN sh.company_id_text
    END AS resolved_company_id,
    CASE s.source
      WHEN 'owner' THEN o.rut
      WHEN 'member' THEN m.rut
      WHEN 'legacy' THEN COALESCE(la.rut,p.rut)
      WHEN 'shared' THEN sh.rut
    END AS rut,
    CASE s.source
      WHEN 'owner' THEN o.first_name
      WHEN 'member' THEN m.first_name
      WHEN 'legacy' THEN COALESCE(la.first_name,u.first_name)
      WHEN 'shared' THEN sh.first_name
    END AS first_name,
    CASE s.source
      WHEN 'owner' THEN o.last_name
      WHEN 'member' THEN m.last_name
      WHEN 'legacy' THEN COALESCE(la.last_name,u.last_name)
      WHEN 'shared' THEN sh.last_name
    END AS last_name,
    CASE s.source
      WHEN 'owner' THEN o.password_hash
      WHEN 'member' THEN m.password_hash
      WHEN 'legacy' THEN COALESCE(la.password_hash,u.password)
      WHEN 'shared' THEN sh.password_hash
    END AS password_hash,
    CASE s.source
      WHEN 'owner' THEN 'administrator'
      WHEN 'member' THEN m.role
      WHEN 'legacy' THEN COALESCE(la.role,p.role,CASE WHEN u.is_staff THEN 'administrator' ELSE 'viewer' END)
      WHEN 'shared' THEN sh.role
    END AS role,
    CASE s.source
      WHEN 'owner' THEN 'company_owner'
      WHEN 'member' THEN 'company_member_'||m.id
      WHEN 'legacy' THEN u.username
      WHEN 'shared' THEN sh.username
    END AS username,
    CASE s.source
      WHEN 'owner' THEN true
      WHEN 'legacy' THEN COALESCE(p.is_primary_administrator,false)
      ELSE false
    END AS primary_administrator,
    CASE s.source
      WHEN 'owner' THEN true
      WHEN 'member' THEN COALESCE((to_jsonb(m)->>'can_delete_plans')::boolean,false)
      WHEN 'legacy' THEN (COALESCE(p.is_primary_administrator,false) OR COALESCE((to_jsonb(p)->>'can_delete_plans')::boolean,false))
      ELSE false
    END AS can_delete_plans,
    CASE WHEN s.source='legacy' THEN u.id END AS tenant_user_id,
    CASE WHEN s.source='legacy' THEN p.cloud_id END AS cloud_id
    FROM app_mobile.sessions s
    LEFT JOIN ${central("companyadminsetup")} o ON s.source='owner' AND o.company_id::text=s.source_key
    LEFT JOIN ${central("companyaccount")} m ON s.source='member' AND m.id::text=s.source_key
    LEFT JOIN ${table(CENTRAL,"auth_user")} u ON s.source='legacy' AND u.id::text=s.source_key AND u.is_active
    LEFT JOIN ${central("userprofile")} p ON s.source='legacy' AND p.user_id=u.id
    LEFT JOIN app_identity.accounts la ON s.source='legacy' AND la.id=p.cloud_id AND la.is_active
    LEFT JOIN (
      SELECT id::text AS id_text,$2::text AS company_id_text,rut,first_name,last_name,password_hash,role,username
      FROM app_identity.accounts WHERE is_active
    ) sh ON s.source='shared' AND sh.id_text=s.source_key
    WHERE s.token_hash=$1 AND s.expires_at>now()`,[tokenHash,LEGACY]);
  requireValue(rows.length===1,"La sesión expiró. Inicia sesión nuevamente.",401);
  const row=rows[0];
  requireValue(row.resolved_company_id && row.password_hash,"La cuenta ya no está habilitada.",401);
  requireValue(await digest(row.password_hash)===row.credential_signature,"La cuenta cambió. Inicia sesión nuevamente.",401);
  const brand=await company(row.resolved_company_id);
  const user:any={
    company_id:row.resolved_company_id,
    rut:row.rut,
    first_name:row.first_name,
    last_name:row.last_name,
    password_hash:row.password_hash,
    role:row.role,
    username:row.username,
    primary_administrator:Boolean(row.primary_administrator),
    can_delete_plans:Boolean(row.can_delete_plans),
    ...(row.tenant_user_id!=null?{tenant_user_id:row.tenant_user_id}:{}),
    ...(row.cloud_id!=null?{cloud_id:row.cloud_id}:{}),
    company_name:brand.name,
    base_color:brand.base_color||"",
    brand_revision:brand.brand_revision||0,
    logo_base64:brand.logo_base64||"",
    principal_id:row.source+":"+row.source_key,
    source:row.source,
    source_key:row.source_key,
  };
  return {user,session:{id:row.id,token_hash:row.token_hash,refresh_hash:row.refresh_hash,source:row.source,source_key:row.source_key,company_id:row.company_id,credential_signature:row.credential_signature,expires_at:row.expires_at,refresh_expires_at:row.refresh_expires_at}};
}
async function body(req:Request) {
  requireValue(Number(req.headers.get('content-length')||0)<=2*1024*1024,'La solicitud supera el tamaño permitido.',413);
  const text=await req.text();requireValue(text.length<=2*1024*1024,'La solicitud supera el tamaño permitido.',413);
  try { return JSON.parse(text||"{}"); } catch { throw new PublicError('Solicitud no válida.'); }
}
function admin(user:any) { requireValue(user.role==="administrator","Solo los administradores pueden realizar esta operación.",403); }
const ensuredOwners = new Set<string>();
async function ensureCompanyOwner(user: any, tx: any = null) {
  if (user.company_id === LEGACY) return null;
  const schema = tenant(user);
  if (ensuredOwners.has(schema)) return null;
  const queryFn = (text: string, values: any[] = []) => tx ? tx.unsafe(text, values) : q(text, values);
  const existing = await queryFn(
    `SELECT u.id, coalesce(p.is_primary_administrator, false) AS is_primary
     FROM ${table(schema, 'auth_user')} u
     LEFT JOIN ${table(schema, 'mobileApp_userprofile')} p ON p.user_id=u.id
     WHERE u.username='company_owner' AND u.is_active LIMIT 1`,
  );
  if (existing.length && existing[0].is_primary) {
    if (!tx) ensuredOwners.add(schema);
    return existing[0].id;
  }
  const setupRows = await queryFn(
    `SELECT rut, first_name, last_name FROM ${central('companyadminsetup')} WHERE company_id=$1::uuid LIMIT 1`,
    [user.company_id],
  );
  if (!setupRows.length) return existing[0]?.id || null;
  const setup = setupRows[0];
  const tables = await queryFn(
    `SELECT table_name FROM information_schema.tables WHERE table_schema=$1 AND table_name IN ('auth_user','mobileApp_userprofile')`,
    [schema],
  );
  if (tables.length < 2) return existing[0]?.id || null;
  const [userRow] = await queryFn(
    `INSERT INTO ${table(schema, 'auth_user')}
     (password,username,first_name,last_name,email,is_staff,is_superuser,is_active,date_joined)
     VALUES ($1,'company_owner',$2,$3,'',true,false,true,now())
     ON CONFLICT (username) DO UPDATE SET first_name=EXCLUDED.first_name,last_name=EXCLUDED.last_name,is_staff=true,is_active=true
     RETURNING id`,
    ['!' + randomToken(), setup.first_name || '', setup.last_name || ''],
  );
  const [hasProfileCol] = await queryFn(
    "SELECT 1 FROM information_schema.columns WHERE table_schema=$1 AND table_name='mobileApp_userprofile' AND column_name='can_delete_plans'",
    [schema],
  );
  if (hasProfileCol) {
    await queryFn(
      `INSERT INTO ${table(schema, 'mobileApp_userprofile')}
       (user_id,rut,role,is_primary_administrator,can_delete_plans,cloud_id,cloud_revision,rut_is_test)
       VALUES ($1,$2,'administrator',true,true,NULL,0,false)
       ON CONFLICT (user_id) DO UPDATE SET rut=EXCLUDED.rut,role='administrator',is_primary_administrator=true,can_delete_plans=true`,
      [userRow.id, setup.rut],
    );
  } else {
    await queryFn(
      `INSERT INTO ${table(schema, 'mobileApp_userprofile')}
       (user_id,rut,role,is_primary_administrator,cloud_id,cloud_revision,rut_is_test)
       VALUES ($1,$2,'administrator',true,NULL,0,false)
       ON CONFLICT (user_id) DO UPDATE SET rut=EXCLUDED.rut,role='administrator',is_primary_administrator=true`,
      [userRow.id, setup.rut],
    );
  }
  await queryFn(
    `INSERT INTO ${table(schema, 'auth_user_user_permissions')}(user_id,permission_id)
     SELECT $1,p.id FROM ${table(schema, 'auth_permission')} p
     JOIN ${table(schema, 'django_content_type')} c ON c.id=p.content_type_id
     WHERE c.app_label='mobileApp' AND p.codename='administer_application'
     ON CONFLICT DO NOTHING`,
    [userRow.id],
  );
  if (!tx) ensuredOwners.add(schema);
  return userRow.id;
}
async function ensureWorkspaceUser(user: any) {
  const schema = tenant(user);
  if (user.source === 'owner' && user.company_id !== LEGACY) {
    const ensuredId = await ensureCompanyOwner(user);
    if (ensuredId) return ensuredId;
  }
  const rows = await q(`SELECT id FROM ${table(schema,'auth_user')} WHERE username=$1 AND is_active`, [user.username]);
  if (rows[0]?.id) return rows[0].id;
  if (user.company_id !== LEGACY && user.source === 'member') {
    const tables = await q(
      `SELECT table_name FROM information_schema.tables WHERE table_schema=$1 AND table_name IN ('auth_user','mobileApp_userprofile')`,
      [schema],
    );
    if (tables.length < 2) return null;
    const isAdmin = user.role === 'administrator';
    const [userRow] = await q(
      `INSERT INTO ${table(schema, 'auth_user')}
       (password,username,first_name,last_name,email,is_staff,is_superuser,is_active,date_joined)
       VALUES ($1,$2,$3,$4,'',$5,false,true,now())
       ON CONFLICT (username) DO UPDATE SET first_name=EXCLUDED.first_name,last_name=EXCLUDED.last_name,is_staff=EXCLUDED.is_staff,is_active=true
       RETURNING id`,
      ['!' + randomToken(), user.username, user.first_name || '', user.last_name || '', isAdmin],
    );
    const [hasProfileCol] = await q(
      "SELECT 1 FROM information_schema.columns WHERE table_schema=$1 AND table_name='mobileApp_userprofile' AND column_name='can_delete_plans'",
      [schema],
    );
    if (hasProfileCol) {
      await q(
        `INSERT INTO ${table(schema, 'mobileApp_userprofile')}
         (user_id,rut,role,is_primary_administrator,can_delete_plans,cloud_id,cloud_revision,rut_is_test)
         VALUES ($1,$2,$3,false,$4,NULL,0,false)
         ON CONFLICT (user_id) DO UPDATE SET rut=EXCLUDED.rut,role=EXCLUDED.role,can_delete_plans=EXCLUDED.can_delete_plans`,
        [userRow.id, user.rut || '', user.role, Boolean(user.can_delete_plans)],
      );
    } else {
      await q(
        `INSERT INTO ${table(schema, 'mobileApp_userprofile')}
         (user_id,rut,role,is_primary_administrator,cloud_id,cloud_revision,rut_is_test)
         VALUES ($1,$2,$3,false,NULL,0,false)
         ON CONFLICT (user_id) DO UPDATE SET rut=EXCLUDED.rut,role=EXCLUDED.role`,
        [userRow.id, user.rut || '', user.role],
      );
    }
    if (isAdmin) {
      await q(
        `INSERT INTO ${table(schema, 'auth_user_user_permissions')}(user_id,permission_id)
         SELECT $1,p.id FROM ${table(schema, 'auth_permission')} p
         JOIN ${table(schema, 'django_content_type')} c ON c.id=p.content_type_id
         WHERE c.app_label='mobileApp' AND p.codename='administer_application'
         ON CONFLICT DO NOTHING`,
        [userRow.id],
      );
    }
    return userRow.id;
  }
  return null;
}
async function userId(user:any) {
  return ensureWorkspaceUser(user);
}

function recipientKeyFor(companyId: string, row: any) {
  if (companyId === LEGACY) return String(row.id);
  if (row.username === 'company_owner' || row.primary_administrator) return 'admin:' + companyId;
  if (String(row.username || '').startsWith('company_member_')) return 'user:' + String(row.username).slice('company_member_'.length);
  return String(row.id);
}

async function directory(user:any, tx?: any) {
  await ensureCompanyOwner(user, tx);
  const queryFn = (text: string, values: any[] = []) => tx ? tx.unsafe(text, values) : q(text, values);
  const rows = await queryFn(`SELECT u.id, u.username,u.first_name,u.last_name,u.is_active,p.rut,p.role,p.rut_is_test,
    (coalesce(p.is_primary_administrator,false) OR u.username='company_owner') AS primary_administrator
    FROM ${table(tenant(user),'auth_user')} u JOIN ${table(tenant(user),'mobileApp_userprofile')} p ON u.id=p.user_id
    WHERE u.is_active ORDER BY u.first_name,u.last_name,u.id`);
  return rows.map((row: any) => ({...row, recipient_key: recipientKeyFor(user.company_id, row)}));
}

async function createUser(user:any,value:any) {
  requireValue(user.primary_administrator,'Solo el administrador principal puede crear usuarios.',403);
  const normalized = rut(String(value.rut||''));
  const first_name = typeof value.first_name==='string' ? value.first_name.trim() : '';
  const last_name = typeof value.last_name==='string' ? value.last_name.trim() : '';
  requireValue(first_name.length>0 && first_name.length<=150 && last_name.length>0 && last_name.length<=150 &&
    ['administrator','worker','viewer'].includes(value.role),'Completa el nombre, apellido y rol.');
  const canDeletePlans = value.can_delete_plans ?? false;
  requireValue(typeof canDeletePlans === 'boolean','El permiso para eliminar planos no es válido.');
  passwordValid(value.password,{rut:normalized,first_name,last_name});
  const hash=await passwordHash(value.password);
  await db.begin(async tx=>{
    await accountAdministration.lockNamespace(tx);
    await accountAdministration.requireAvailableRut(tx,normalized);
    const id=crypto.randomUUID(), companySchema=tenant(user);
    let username, registryId=null;
    if(user.company_id===LEGACY) {
      username='cuenta_'+id.replaceAll('-','');registryId=id;
      await tx.unsafe('INSERT INTO app_identity.accounts(id,username,rut,first_name,last_name,password_hash,role) VALUES($1,$2,$3,$4,$5,$6,$7)',
        [id,username,normalized,first_name,last_name,hash,value.role]);
    } else {
      const [hasCompanyCol]=await tx.unsafe("SELECT 1 FROM information_schema.columns WHERE table_schema=$1 AND table_name='mobileApp_companyaccount' AND column_name='can_delete_plans'",[CENTRAL]);
      const [account]=hasCompanyCol
        ? await tx.unsafe(`INSERT INTO ${central('companyaccount')}(company_id,rut,first_name,last_name,password_hash,role,can_delete_plans)
            VALUES ($1,$2,$3,$4,$5,$6,$7) RETURNING id`,[user.company_id,normalized,first_name,last_name,hash,value.role,canDeletePlans])
        : await tx.unsafe(`INSERT INTO ${central('companyaccount')}(company_id,rut,first_name,last_name,password_hash,role)
            VALUES ($1,$2,$3,$4,$5,$6) RETURNING id`,[user.company_id,normalized,first_name,last_name,hash,value.role]);
      username='company_member_'+account.id;
    }
    const [local]=await tx.unsafe(`INSERT INTO ${table(companySchema,'auth_user')}
      (password,username,first_name,last_name,email,is_staff,is_superuser,is_active,date_joined)
      VALUES ($1,$2,$3,$4,'',$5,false,true,now()) RETURNING id`,[registryId?hash:'!'+randomToken(),username,first_name,last_name,value.role==='administrator']);
    const [hasProfileCol]=await tx.unsafe("SELECT 1 FROM information_schema.columns WHERE table_schema=$1 AND table_name='mobileApp_userprofile' AND column_name='can_delete_plans'",[companySchema]);
    if(hasProfileCol) {
      await tx.unsafe(`INSERT INTO ${table(companySchema,'mobileApp_userprofile')}
        (user_id,rut,role,is_primary_administrator,can_delete_plans,cloud_id,cloud_revision,rut_is_test)
        VALUES ($1,$2,$3,false,$4,$5,$6,false)`,[local.id,normalized,value.role,canDeletePlans,registryId,registryId?1:0]);
    } else {
      await tx.unsafe(`INSERT INTO ${table(companySchema,'mobileApp_userprofile')}
        (user_id,rut,role,is_primary_administrator,cloud_id,cloud_revision,rut_is_test)
        VALUES ($1,$2,$3,false,$4,$5,false)`,[local.id,normalized,value.role,registryId,registryId?1:0]);
    }
    if(value.role==='administrator') await tx.unsafe(`INSERT INTO ${table(companySchema,'auth_user_user_permissions')}(user_id,permission_id)
      SELECT $1,p.id FROM ${table(companySchema,'auth_permission')} p JOIN ${table(companySchema,'django_content_type')} c ON c.id=p.content_type_id
      WHERE c.app_label='mobileApp' AND p.codename='administer_application' ON CONFLICT DO NOTHING`,[local.id]);
  });
  return {message:'Usuario creado. Ya puede iniciar sesión con su RUT.'};
}

function passwordValid(value:any, person:any) {
  requireValue(typeof value==='string' && value.length>=8 && value.length<=256 && !/^\d+$/.test(value),
    'La contraseña debe tener entre 8 y 256 caracteres e incluir caracteres que no sean números.');
  const normalized=value.toLowerCase().replace(/[^\p{L}\d]/gu,'');
  for(const field of [person.rut,person.first_name,person.last_name]) {
    const comparable=String(field||'').toLowerCase().replace(/[^\p{L}\d]/gu,'');
    requireValue(comparable.length<4 || !normalized.includes(comparable),'Usa una contraseña que no incluya tu RUT, nombre o apellido.');
  }
  requireValue(!['password','password123','contraseña','contraseña123','qwerty123','admin123','123456789a'].includes(normalized),'Elige una contraseña menos común.');
}

async function changePassword(user:any,value:any) {
  requireValue(typeof value.current_password==='string' && value.current_password.length<=256
    && await verifyPassword(value.current_password,user.password_hash),'La contraseña actual es incorrecta.',400);
  passwordValid(value.new_password,user);
  const hash=await passwordHash(value.new_password);
  await db.begin(async tx=>{
    let rows;
    if(user.source==='shared'||user.cloud_id) {
      rows=await tx.unsafe('UPDATE app_identity.accounts SET password_hash=$2,revision=revision+1 WHERE id=$1 AND password_hash=$3 AND is_active RETURNING id',
        [user.cloud_id||user.source_key,hash,user.password_hash]);
    } else if(user.source==='owner') {
      rows=await tx.unsafe(`UPDATE ${central('companyadminsetup')} SET password_hash=$2 WHERE company_id=$1 AND password_hash=$3 RETURNING company_id`,[user.company_id,hash,user.password_hash]);
    } else if(user.source==='member') {
      rows=await tx.unsafe(`UPDATE ${central('companyaccount')} SET password_hash=$2 WHERE id=$1 AND company_id=$4 AND password_hash=$3 RETURNING id`,[user.source_key,hash,user.password_hash,user.company_id]);
    } else {
      rows=await tx.unsafe(`UPDATE ${table(CENTRAL,'auth_user')} SET password=$2 WHERE id=$1 AND password=$3 AND is_active RETURNING id`,[user.source_key,hash,user.password_hash]);
    }
    requireValue(rows.length===1,'La contraseña cambió en otra sesión.',409);
    await tx.unsafe('DELETE FROM app_mobile.sessions WHERE source=$1 AND source_key=$2',[user.source,user.source_key]);
  });
  return {changed:true};
}
async function projectEditGrant(user:any,key:string,owner:string) {
  if(!['administrator','worker'].includes(user.role)) return {level:null,sector_id:''};
  if(user.primary_administrator||owner===user.username) return {level:'full',sector_id:''};
  const uid=await userId(user);
  const [grant]=await q(`SELECT to_jsonb(g)->>'level' AS level,to_jsonb(g)->>'sector_id' AS sector_id
    FROM ${table(tenant(user),'mobileApp_planeditgrant')} g WHERE user_id=$1 AND cloud_key=$2`,[uid,key]);
  if(grant?.level==='sector') return {level:'sector',sector_id:grant.sector_id||''};
  if(grant?.level==='add') return {level:'add',sector_id:''};
  const level=user.role==='administrator' || grant?.level==='full' ? 'full' : grant ? 'add' : null;
  return {level,sector_id:''};
}

async function canEdit(user:any,key:string,owner:string,sectorId?:string) {
  const grant=await projectEditGrant(user,key,owner);
  if(grant.level==='sector') return Boolean(grant.sector_id) && grant.sector_id===sectorId;
  return grant.level!==null;
}
const credentialsCache=new Map<string,{value:any,expires:number}>();
const credentialsInflight=new Map<string,Promise<any>>();
async function credentials(user:any) {
  const cached=credentialsCache.get(user.company_id);
  if(cached && cached.expires>Date.now()) return cached.value;
  const inflight=credentialsInflight.get(user.company_id);
  if(inflight) return inflight;
  const promise=(async()=>{
    const rows=await q(`SELECT a.account_id,s.decrypted_secret,d.root_id,d.folder_ids FROM ${central('drivestorageaccount')} a
      JOIN vault.decrypted_secrets s ON s.id=a.secret_id AND s.name='planos_drive_account_'||replace(a.id::text,'-','')
      LEFT JOIN ${central('companydriveconnection')} d ON d.company_id=a.company_id WHERE a.company_id=$1::uuid`,[user.company_id]);
    requireValue(rows.length===1,"No está disponible la autorización de almacenamiento de esta empresa.",503);
    const payload=JSON.parse(rows[0].decrypted_secret);
    requireValue(payload.account_id===rows[0].account_id,"La autorización de almacenamiento no coincide.",503);
    const value={oauth:payload,folders:rows[0].folder_ids||{pdf:'1d7sf6i8zPsi52JVQJuaPu-Vv25GHHXoX',excel:'13sc_1Nt_LBWvKNlGPV42LLb6XP6Qd0-s'},root:rows[0].root_id||'root'};
    credentialsCache.set(user.company_id,{value,expires:Date.now()+60_000});
    return value;
  })();
  credentialsInflight.set(user.company_id,promise);
  try { return await promise; }
  finally { if(credentialsInflight.get(user.company_id)===promise) credentialsInflight.delete(user.company_id); }
}
const driveTokens=new Map<string,{signature:string,token:string,expires:number}>();
const driveTokenRefreshes=new Map<string,Promise<{signature:string,token:string,expires:number}>>();
async function drive(user:any,path:string,options:RequestInit={}) {
  const {oauth}=await credentials(user);
  const signature=await digest(JSON.stringify(oauth));
  let cached=driveTokens.get(user.company_id);
  if(!cached||cached.signature!==signature||cached.expires<Date.now()) {
    let refreshing=driveTokenRefreshes.get(user.company_id);
    if(!refreshing) {
      refreshing=(async()=>{
        const refresh=await fetch('https://oauth2.googleapis.com/token',{method:'POST',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:new URLSearchParams({client_id:oauth.client_id,client_secret:oauth.client_secret,refresh_token:oauth.refresh_token,grant_type:'refresh_token'})});
        const authorization=await refresh.json();
        requireValue(refresh.ok && authorization.access_token,"La autorización de almacenamiento necesita renovarse desde el panel del dueño.",503);
        const entry={signature,token:authorization.access_token,expires:Date.now()+Math.max(60,Number(authorization.expires_in||3600)-120)*1000};
        driveTokens.set(user.company_id,entry);
        return entry;
      })();
      driveTokenRefreshes.set(user.company_id,refreshing);
    }
    try {
      cached=await refreshing;
    } finally {
      if(driveTokenRefreshes.get(user.company_id)===refreshing) driveTokenRefreshes.delete(user.company_id);
    }
  }
  const headers=new Headers(options.headers);headers.set('Authorization','Bearer '+cached.token);
  const response=await fetch(path.startsWith('https://www.googleapis.com/')?path:'https://www.googleapis.com/drive/v3'+path,{...options,headers});
  if(response.status===401) { driveTokens.delete(user.company_id); driveTokenRefreshes.delete(user.company_id); credentialsCache.delete(user.company_id); }
  return response;
}
const {projects,projectsWithMeta,project,liveState,setAutoSave,permittedFile,computeMetadataRevision}=createProjects({db,q,table,tenant,mirror,requireValue,getPublications:()=>publications,getRepairs:()=>repairs,getSpareParts:()=>spareParts,userId});

async function editGrants(user:any,id:string,req:Request) {
  const item=(await projects(user)).find((candidate:any)=>candidate.id===id||candidate.projectKey===id);
  requireValue(item && ['administrator','worker'].includes(user.role),
    'Solo el dueño del plano, el administrador principal o el creador de un sector puede gestionar estos permisos.',403);
  const schema=tenant(user), grants=table(schema,'mobileApp_planeditgrant');
  const columns=await q(`SELECT column_name FROM information_schema.columns
    WHERE table_schema=$1 AND table_name='mobileApp_planeditgrant' AND column_name IN ('level','sector_id')`,[schema]);
  const supportsLevels=columns.some(row=>row.column_name==='level');
  const supportsSectors=supportsLevels&&columns.some(row=>row.column_name==='sector_id');
  const sectorsById=new Map<string,{id:string,name:string,page:number,created_by:string}>();
  const [plan]=await q(`SELECT to_jsonb(p)->'sectors' AS sectors FROM ${table(schema,'mobileApp_pdfplan')} p
    WHERE (p.cloud_origin=$1 OR p.cloud_key=$2) AND p.draft_of_id IS NULL ORDER BY p.imported_at DESC LIMIT 1`,[item.source,item.projectKey]);
  const [published]=await q(`SELECT manifest->'sectors' AS sectors FROM app_mobile.projects
    WHERE company_id=$1::uuid AND project_key=$2 AND deleted_at IS NULL`,[user.company_id,item.projectKey]);
  for(const sector of [...(Array.isArray(plan?.sectors)?plan.sectors:[]),...(Array.isArray(published?.sectors)?published.sectors:[])]) {
    if(typeof sector?.id==='string') {
      const existing=sectorsById.get(sector.id);
      const createdBy=typeof sector.created_by==='string'&&sector.created_by?sector.created_by:(existing?.created_by||'');
      sectorsById.set(sector.id,{id:sector.id,name:sector.name,page:sector.page||1,created_by:createdBy});
    }
  }
  const isFullManager=item.owner_username===user.username||Boolean(user.primary_administrator);
  let manageableSectors=sectorsById;
  if(!isFullManager) {
    const callerGrant=await projectEditGrant(user,item.projectKey,item.owner_username);
    const ownSectors=[...sectorsById.values()].filter(sector=>sector.created_by===user.username);
    requireValue(callerGrant.level!==null&&ownSectors.length>0,
      'Solo el dueño del plano, el administrador principal o el creador de un sector puede gestionar estos permisos.',403);
    manageableSectors=new Map(ownSectors.map(sector=>[sector.id,sector]));
  }
  const allMembers=await directory(user);
  const viewerIds=new Set(allMembers.filter((member:any)=>member.role==='viewer').map((member:any)=>String(member.id)));
  const existingRows=await q(`SELECT user_id,to_jsonb(g)->>'level' AS level,COALESCE(to_jsonb(g)->>'sector_id','') AS sector_id
    FROM ${grants} g WHERE cloud_key=$1`,[item.projectKey]);
  const existingByUser=new Map(existingRows.map((grant:any)=>[String(grant.user_id),grant]));
  const members=allMembers.filter((member:any)=>{
    if(member.username===user.username||member.username===item.owner_username||member.primary_administrator) return false;
    if(!['administrator','worker'].includes(member.role)) return false;
    if(!isFullManager) {
      if(user.role!=='administrator'&&member.role==='administrator') return false;
      const grant=existingByUser.get(String(member.id));
      if(grant && (grant.level!=='sector'||!manageableSectors.has(grant.sector_id))) return false;
    }
    return true;
  });
  const allowedLevels=isFullManager?['add','sector','full']:['sector'];
  if(req.method==='POST') {
    const value=await body(req);
    requireValue(supportsLevels, 'Los permisos por nivel aún no están disponibles en esta empresa.',503);
    requireValue(value && typeof value==='object' && !Array.isArray(value),'Seleccione una lista válida de usuarios.');
    const permitted=new Set(members.map((member:any)=>String(member.id)));
    const byLevel=Object.hasOwn(value,'grants');
    requireValue(isFullManager||byLevel,'Indica los permisos por sector usando la lista de concesiones.');
    const entries=byLevel?value.grants:Array.isArray(value.user_ids)?value.user_ids.map((user_id:any)=>({user_id,level:'add'})):null;
    requireValue(Array.isArray(entries)&&entries.length<=1000,'Seleccione una lista válida de usuarios.');
    const requested=new Map<string,{level:string,sector_id:string}>();
    const preservedOrphans=new Set<string>();
    for(const entry of entries) {
      const uid=String(entry?.user_id);
      const level=entry?.level;
      requireValue(!viewerIds.has(uid),'No se pueden otorgar permisos a usuarios visualizadores.');
      requireValue(Number.isSafeInteger(entry?.user_id)&&permitted.has(uid)&&!requested.has(uid)&&!preservedOrphans.has(uid),
        'Solo puedes autorizar trabajadores o administradores activos de tu empresa con un nivel válido.');
      if(isFullManager && level==='__deleted_sector__') {
        preservedOrphans.add(uid);
        continue;
      }
      requireValue(allowedLevels.includes(level),
        'Solo puedes autorizar trabajadores o administradores activos de tu empresa con un nivel válido.');
      const sectorId=level==='sector'?entry.sector_id:'';
      requireValue(level!=='sector'||(supportsSectors&&manageableSectors.has(sectorId)), 'Seleccione un sector publicado del plano.');
      requested.set(uid,{level,sector_id:sectorId});
    }
    await db.begin(async tx=>{
      await tx.unsafe('SELECT pg_advisory_xact_lock(hashtextextended($1,0))',[user.company_id+'/'+item.projectKey]);
      await tx.unsafe(`SELECT id FROM ${table(schema,'mobileApp_pdfplan')}
        WHERE cloud_key=$1 AND draft_of_id IS NULL FOR UPDATE`,[item.projectKey]);
      const previous=await tx.unsafe(`SELECT user_id::text AS user_id,level,COALESCE(to_jsonb(g)->>'sector_id','') AS sector_id
        FROM ${grants} g WHERE cloud_key=$1 FOR UPDATE`,[item.projectKey]);
      const previousUsers=new Set(previous.map(grant=>grant.user_id));
      const rank:Record<string,number>={sector:1,add:2,full:3};
      const [hasCadTable] = await tx.unsafe(
        "SELECT 1 FROM information_schema.tables WHERE table_schema=$1 AND table_name='mobileApp_plan'",
        [schema],
      );
      const draftModels = hasCadTable ? ['mobileApp_pdfplan', 'mobileApp_plan'] : ['mobileApp_pdfplan'];
      const invalidate=async (uid:string)=>{
        for(const model of draftModels) {
          const plans=table(schema,model);
          await tx.unsafe(`UPDATE ${plans} AS draft SET draft_version='permission_changed' FROM ${plans} AS original
            WHERE draft.draft_of_id=original.id AND original.cloud_key=$1 AND draft.draft_user_id=$2`,[item.projectKey,uid]);
        }
      };
      if(isFullManager) {
        for(const grant of previous) {
          if(preservedOrphans.has(grant.user_id) && grant.level==='sector') {
            requested.set(grant.user_id,{level:grant.level,sector_id:grant.sector_id});
          }
          if(!byLevel && requested.has(grant.user_id)) requested.set(grant.user_id,{level:grant.level,sector_id:grant.sector_id});
          const next=requested.get(grant.user_id);
          if(!next || rank[next.level]<rank[grant.level] || (next.level==='sector' && next.sector_id!==grant.sector_id))
            await invalidate(grant.user_id);
          if(!next) await tx.unsafe(`DELETE FROM ${grants} WHERE cloud_key=$1 AND user_id=$2`,[item.projectKey,grant.user_id]);
        }
        for(const [uid,grant] of requested) {
          if(grant.level==='sector'&&!previousUsers.has(uid)) await invalidate(uid);
          if(supportsSectors) {
            await tx.unsafe(`INSERT INTO ${grants}(cloud_key,user_id,level,sector_id) VALUES ($1,$2,$3,$4)
              ON CONFLICT (cloud_key,user_id) DO UPDATE SET level=EXCLUDED.level,sector_id=EXCLUDED.sector_id`,
              [item.projectKey,uid,grant.level,grant.sector_id]);
          } else {
            await tx.unsafe(`INSERT INTO ${grants}(cloud_key,user_id,level) VALUES ($1,$2,$3)
              ON CONFLICT (cloud_key,user_id) DO UPDATE SET level=EXCLUDED.level`,[item.projectKey,uid,grant.level]);
          }
        }
      } else {
        for(const grant of previous) {
          if(grant.level!=='sector'||!manageableSectors.has(grant.sector_id)) {
            requireValue(!requested.has(grant.user_id),'No puedes modificar permisos asignados fuera de tus sectores.');
            continue;
          }
          const next=requested.get(grant.user_id);
          if(!next || next.sector_id!==grant.sector_id) await invalidate(grant.user_id);
          if(!next) await tx.unsafe(`DELETE FROM ${grants} WHERE cloud_key=$1 AND user_id=$2`,[item.projectKey,grant.user_id]);
        }
        for(const [uid,grant] of requested) {
          const prev=previous.find((row:any)=>row.user_id===uid);
          if(!prev || prev.sector_id!==grant.sector_id) await invalidate(uid);
          await tx.unsafe(`INSERT INTO ${grants}(cloud_key,user_id,level,sector_id) VALUES ($1,$2,$3,$4)
            ON CONFLICT (cloud_key,user_id) DO UPDATE SET level=EXCLUDED.level,sector_id=EXCLUDED.sector_id`,
            [item.projectKey,uid,grant.level,grant.sector_id]);
        }
      }
    });
  }
  const current = new Map((await q(`SELECT user_id,to_jsonb(g)->>'level' AS level,COALESCE(to_jsonb(g)->>'sector_id','') AS sector_id
    FROM ${grants} g WHERE cloud_key=$1`,[item.projectKey])).map((grant:any)=>[String(grant.user_id),grant]));
  const cleanMemberName=(member:any)=>{
    const full=[member.first_name,member.last_name].filter(Boolean).join(' ').trim();
    if(full) return full;
    if(typeof member.rut==='string'&&member.rut.trim()) return member.rut.trim();
    const uname=typeof member.username==='string'?member.username:'';
    return uname && uname!=='company_owner' && !uname.startsWith('company_member_') ? uname : 'Usuario';
  };
  return {supports_levels:supportsLevels,supports_sectors:supportsSectors,permission_scope:isFullManager?'full':'sector_creator',
    allowed_levels:allowedLevels,sectors:[...manageableSectors.values()],users:members.map((member:any)=>{
      const grant=current.get(String(member.id));
      return {id:Number(member.id),name:cleanMemberName(member),
        can_edit:Boolean(grant),level:grant?.level||(grant?'add':''),sector_id:grant?.sector_id||''};
    })};
}
async function projectMetadata(user:any,id:string,prefetchedItem:any=null) {
  const item=prefetchedItem||await project(user,id),schema=mirror(user),tenantSchema=tenant(user);
  requireValue(item.kind==='pdf'&&!item.archive,'Este proyecto utiliza su propio archivo portable.',400);
  const [rows, sheets, tenantPlans]=await Promise.all([
    q(`SELECT p.id,p.name,p.display_settings,to_jsonb(p)->'sectors' AS sectors,w.plan_mode
      FROM ${table(schema,'pdf_plans')} p LEFT JOIN ${table(schema,'workbook_documents')} w ON w.drive_file_id=$2
      WHERE p.drive_file_id=$1 AND (p.workbook_id=w.id OR p.listing_id=w.id)`,[item.source,item.workbook]),
    q(`SELECT s.name,s.is_listing,s.is_primary,s.is_protected,s.listing_order,s.origin_uuid::text
      FROM ${table(schema,'plan_workbook_sheets')} s JOIN ${table(schema,'workbook_documents')} w ON w.id=s.workbook_id
      WHERE w.drive_file_id=$1 ORDER BY s.id`,[item.workbook]),
    q(`SELECT id,name,to_jsonb(p)->'sectors' AS sectors,display_settings,(to_jsonb(p)->>'auto_save') AS auto_save
      FROM ${table(tenantSchema,'mobileApp_pdfplan')} p
      WHERE (cloud_origin=$1 OR cloud_key=$2) AND draft_of_id IS NULL
      ORDER BY (cloud_key=$2) DESC, id DESC LIMIT 1`,
      [item.source,item.projectKey]),
  ]);
  requireValue(rows.length===1,'El PDF y el Excel ya no corresponden al mismo proyecto. Actualiza la lista.',409);
  const p=rows[0];
  const [tenantPlan]=tenantPlans;
  if (tenantPlan) {
    const tenantMarkers=await q(
      `SELECT m.page,m.x,m.y,m.label,m.sheet_name AS sheet,m.has_area,m.area_radius_x,m.area_radius_y,
              to_jsonb(m)->>'sector_id' AS sector_id,m.area_color,m.area_shape,m.button_color,m.show_description,
              m.piece_source,m.button_scale,m.category_id::text,c.name AS category_name,
              m.descriptions,m.button_creator,m.last_maintenance::text AS last_date,m.maintenance_interval,
              m.maintenance_unit,m.maintenance_key::text,m.maintenance_responsibles,m.maintenance_supervisors,
              to_jsonb(m)->'maintenance_defects' AS maintenance_defects
       FROM ${table(tenantSchema,'mobileApp_pdfmarker')} m
       LEFT JOIN ${table(tenantSchema,'mobileApp_buttoncategory')} c ON c.id=m.category_id
       WHERE m.plan_id=$1 ORDER BY m.id`,
      [tenantPlan.id],
    );
    const markers=tenantMarkers.map((m:any)=>{
      const out:any={
        page:m.page,x:m.x,y:m.y,label:m.label||'',sheet:m.sheet||'',has_area:Boolean(m.has_area),
        area_radius_x:m.area_radius_x??null,area_radius_y:m.area_radius_y??null,
        sector_id:m.sector_id??null,area_color:m.area_color||'rgba(59, 130, 246, 0.25)',
        area_shape:m.area_shape||'ellipse',button_color:m.button_color||'',
        show_description:Boolean(m.show_description),piece_source:Boolean(m.piece_source),
        button_scale:m.button_scale??1,category_id:m.category_id||null,category_name:m.category_name||'',
        descriptions:Array.isArray(m.descriptions)?m.descriptions:undefined,
        button_creator:m.button_creator||undefined,
        maintenance_key:m.maintenance_key||undefined,
        maintenance_responsibles:Array.isArray(m.maintenance_responsibles)?m.maintenance_responsibles:undefined,
        maintenance_supervisors:Array.isArray(m.maintenance_supervisors)?m.maintenance_supervisors:undefined,
        maintenance_defects:Array.isArray(m.maintenance_defects)?m.maintenance_defects:undefined,
      };
      if (m.last_date && m.maintenance_interval && m.maintenance_unit) {
        out.maintenance={last_date:m.last_date,interval:Number(m.maintenance_interval),unit:m.maintenance_unit};
      }
      return out;
    });
    return {
      name:tenantPlan.name||p.name,
      display_settings:tenantPlan.display_settings||p.display_settings||{},
      plan_mode:p.plan_mode||'imported',
      auto_save:true,
      markers,
      sectors:tenantPlan.sectors||p.sectors||[],
      sheets,
      source:'tenant',
    };
  }
  const markers=await q(`SELECT m.page,m.x,m.y,m.label,m.sheet_name AS sheet,m.has_area,m.area_radius_x,m.area_radius_y,
    to_jsonb(m)->>'sector_id' AS sector_id,
    m.area_color,m.area_shape,m.button_color,m.show_description,m.piece_source,m.button_scale,m.category_id::text,c.name AS category_name
    FROM ${table(schema,'pdf_markers')} m LEFT JOIN ${table(schema,'button_categories')} c ON c.id=m.category_id
    WHERE m.plan_id=$1 ORDER BY m.id`,[p.id]);
  return {name:p.name,display_settings:p.display_settings||{},plan_mode:p.plan_mode||'imported',
    auto_save:true,markers,sectors:p.sectors||[],sheets,source:'mirror'};
}
async function projectSheetsDelta(user:any,id:string,value:any) {
  requireValue(value&&typeof value==='object'&&!Array.isArray(value),'Solicitud delta no válida.');
  const rawHashes=value.sheet_hashes;
  requireValue(rawHashes==null||(typeof rawHashes==='object'&&!Array.isArray(rawHashes)),'Las huellas de hojas no son válidas.');
  const clientHashes:Record<string,string>={};
  if(rawHashes) {
    const entries=Object.entries(rawHashes);
    requireValue(entries.length<=5005,'Demasiadas hojas en la consulta delta.');
    for(const [k,v] of entries) {
      requireValue(typeof k==='string'&&k.length>0&&k.length<=31&&typeof v==='string'&&/^[a-f0-9]{16,128}$/i.test(v),'Huella de hoja no válida.');
      clientHashes[k]=v.toLowerCase();
    }
  }
  const item=await project(user,id);
  const metadata=await projectMetadata(user,id,item);
  const wbMd5=String(item.workbook_md5||item.workbookMetadata?.md5Checksum||'');
  const [cachedRow]=await q("SELECT files->'workbook_sheet_cache' AS cache FROM app_mobile.projects WHERE company_id=$1::uuid AND project_key=$2 AND deleted_at IS NULL LIMIT 1",[user.company_id,item.projectKey]);
  const cache=cachedRow?.cache;
  if(wbMd5&&cache?.md5===wbMd5&&cache?.hashes&&Array.isArray(cache.order)&&Object.keys(clientHashes).length>0) {
    const remoteSet=new Set<string>(cache.order);
    const changed=cache.order.filter((name:string)=>clientHashes[name]!==cache.hashes[name]);
    const deleted=Object.keys(clientHashes).filter(name=>!remoteSet.has(name));
    if(!changed.length&&!deleted.length) {
      return {mode:'metadata',full_required:false,workbook_md5:wbMd5,sheet_order:cache.order,sheet_hashes:cache.hashes,changed_sheets:[],deleted_sheets:[],metadata};
    }
  }
  const driveRes=await drive(user,'/files/'+item.workbook+'?alt=media');
  requireValue(driveRes.ok,'No se pudo descargar el Excel compartido para comparar cambios.',driveRes.status===404?404:503);
  const wbBytes=new Uint8Array(await driveRes.arrayBuffer());
  try {
    const delta=await computeSheetDelta(wbBytes,clientHashes);
    if(wbMd5) {
      await q("UPDATE app_mobile.projects SET files=jsonb_set(COALESCE(files,'{}'::jsonb),'{workbook_sheet_cache}',$3::jsonb,true) WHERE company_id=$1::uuid AND project_key=$2 AND deleted_at IS NULL",
        [user.company_id,item.projectKey,db.json({md5:wbMd5,order:delta.sheet_order,hashes:delta.sheet_hashes})]).catch(()=>{});
    }
    if(delta.mode==='full') {
      return {mode:'full',full_required:true,workbook_md5:wbMd5,sheet_order:delta.sheet_order,sheet_hashes:delta.sheet_hashes,
        changed_sheets:delta.changed_sheets,deleted_sheets:delta.deleted_sheets,metadata};
    }
    return {
      mode:delta.mode,
      full_required:false,
      workbook_md5:wbMd5,
      sheet_order:delta.sheet_order,
      sheet_hashes:delta.sheet_hashes,
      changed_sheets:delta.changed_sheets,
      deleted_sheets:delta.deleted_sheets,
      delta_xlsx_base64:delta.deltaBytes?uint8ToBase64(delta.deltaBytes):'',
      metadata,
    };
  } catch (err) {
    console.warn('sheets-delta fallback to full workbook', err instanceof Error ? err.message : String(err));
    return {mode:'full',full_required:true,workbook_md5:wbMd5,metadata};
  }
}
async function pieceCatalog(user:any) {
  const schema=mirror(user);
  const [companyCatalog]=await q(`SELECT drive_file_id FROM ${table(schema,'piece_library_registry')} WHERE singleton`);
  const id=companyCatalog?.drive_file_id||null;
  const index=id ? await q(`SELECT id::text,name,category_id::text,category_name,sheet_name AS sheet,updated_at::text AS version
    FROM ${table(schema,'saved_pieces')} WHERE drive_file_id=$1 ORDER BY sheet_name,id`,[id]) : [];
  const deleted=await q(`SELECT id::text FROM ${table(schema,'piece_deletions')} ORDER BY id`);
  const deletedIds=deleted.map((row:any)=>row.id);
  return {file:id,index,deleted:deletedIds,revision:await digest(JSON.stringify([id,index,deletedIds]))};
}
const spareParts=createSpareParts({db,q,table,tenant,requireValue,inbox:{touch:(user:any,ids:any,tx?:any)=>inbox.touch(user,ids,tx),hasCreatedAtColumn:(user:any,tx?:any)=>inbox.hasCreatedAtColumn(user,tx)}});
const inbox=createInbox({q,db,table,tenant,userId,drive,credentials,requireValue,spareParts,ensureCompanyOwner});
const repairs=createRepairs({db,q,table,tenant,drive,credentials,requireValue,PublicError,inbox,directory,recipientKeyFor,spareParts});
const findProject=async(user:any,key:string)=>{
  try { return await project(user,key,{versionOnly:true}); }
  catch(error:any) { if(error?.status===404) return null; throw error; }
};
const publications=createPublications({q,db,table,mirror,tenant,project,projects,findProject,canEdit,drive,credentials,requireValue,PublicError,digest,repairs,computeMetadataRevision,spareParts,liveState});

async function administration(user:any,action:string,req:Request) {
  admin(user);
  const schema=tenant(user),uid=await userId(user);
  if(req.method==='GET') {
    const requests=await q(`SELECT id,cloud_id,first_name,last_name,rut,created_at,status FROM ${central('registrationrequest')} WHERE company_id=$1::uuid AND status='pending' ORDER BY created_at`,[user.company_id]);
    const publicRequests=requests.map((r:any)=>({...r,name:(r.first_name+' '+r.last_name).trim(),company_name:user.company_name,reviewed_at:null,reviewed_by:null,user_id:null}));
    if(action==='requests/pending') return {requests:publicRequests};
    const users=await accountAdministration.list(user);
    const categories=await q(`SELECT id::text,name,maintenance_required FROM ${table(schema,'mobileApp_buttoncategory')} ORDER BY name`);
    return {users,requests:publicRequests,categories,roles:[],groups:[],plans:[],can_manage_administrators:!!user.primary_administrator,
        can_create_users:!!user.primary_administrator};
  }
  requireValue(req.method==='POST','Método no permitido.',405);
  const value=await body(req);
  if(action==='users') return value.action==='create' ? createUser(user,value) : accountAdministration.mutate(user,value);
  if(action==='categories') {
    if(!value.action)value.action=value.id?'update':'create';
    requireValue(value.action==='create'||value.action==='update'||value.action==='delete','Acción de categoría no válida.');
    const uuidPattern=/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
    if(value.action==='delete') {
      requireValue(uuidPattern.test(String(value.id||'')),'La categoría seleccionada no es válida.');
      await db.begin(async tx=>{
        for(const childTable of ['mobileApp_pdfmarker','mobileApp_savedmotor','mobileApp_sparepart','mobileApp_motor']) {
          const [exists]=await tx.unsafe("SELECT 1 FROM information_schema.columns WHERE table_schema=$1 AND table_name=$2 AND column_name='category_id'",[schema,childTable]);
          if(exists) await tx.unsafe(`UPDATE ${table(schema,childTable)} SET category_id=NULL WHERE category_id=$1::uuid`,[value.id]);
        }
        await tx.unsafe(`DELETE FROM ${table(schema,'mobileApp_buttoncategory')} WHERE id=$1::uuid`,[value.id]);
      });
      return {deleted:true};
    }
    const name=String(value.name||'').trim();requireValue(name&&name.length<=80,'Ingresa un nombre de categoría válido.');
    requireValue(typeof value.maintenance_required==='boolean','Elige si la categoría requiere mantención.');
    if(value.action==='update') requireValue(uuidPattern.test(String(value.id||'')),'La categoría seleccionada no es válida.');
    try {
      if(value.action==='create') await q(`INSERT INTO ${table(schema,'mobileApp_buttoncategory')}(id,name,maintenance_required) VALUES($1::uuid,$2,$3)`,[crypto.randomUUID(),name,value.maintenance_required]);
      else await q(`UPDATE ${table(schema,'mobileApp_buttoncategory')} SET name=$2,maintenance_required=$3 WHERE id=$1::uuid`,[value.id,name,value.maintenance_required]);
    } catch(error:any) {
      if(error?.code==='23505') throw new PublicError('Ya existe una categoría con ese nombre.',409);
      throw error;
    }
    const saved=await q(`SELECT id::text,name,maintenance_required FROM ${table(schema,'mobileApp_buttoncategory')} WHERE lower(name)=lower($1)`,[name]);
    requireValue(saved.length,'La categoría seleccionada no existe.',404);
    return saved[0];
  }
  if(action==='requests') {
    requireValue(['approve','reject'].includes(value.action)&&['viewer','worker','administrator'].includes(value.role||'viewer'),'Decisión no válida.');
    await db.begin(async tx=>{
      const rows=await tx.unsafe(`SELECT * FROM ${central('registrationrequest')} WHERE id=$1::bigint AND company_id=$2::uuid FOR UPDATE`,[value.id,user.company_id]);
      requireValue(rows.length&&rows[0].status==='pending','La solicitud ya fue atendida.',409);
      const item=rows[0];
      if(user.company_id===LEGACY) {
        const result=await tx.unsafe('SELECT app_identity.review_registration($1::uuid,$2,$3,$4) AS result',[item.cloud_id,value.action,value.role||'viewer',user.username]);
        requireValue(!result[0].result.error,result[0].result.error||'No se pudo revisar la solicitud.',409);
      } else if(value.action==='approve') {
        const [hasCompanyCol]=await tx.unsafe("SELECT 1 FROM information_schema.columns WHERE table_schema=$1 AND table_name='mobileApp_companyaccount' AND column_name='can_delete_plans'",[CENTRAL]);
        if(hasCompanyCol) {
          await tx.unsafe(`INSERT INTO ${central('companyaccount')}(company_id,rut,first_name,last_name,password_hash,role,can_delete_plans) VALUES($1::uuid,$2,$3,$4,$5,$6,false)`,[user.company_id,item.rut,item.first_name,item.last_name,item.password_hash,value.role]);
        } else {
          await tx.unsafe(`INSERT INTO ${central('companyaccount')}(company_id,rut,first_name,last_name,password_hash,role) VALUES($1::uuid,$2,$3,$4,$5,$6)`,[user.company_id,item.rut,item.first_name,item.last_name,item.password_hash,value.role]);
        }
      }
      await tx.unsafe(`UPDATE ${central('registrationrequest')} SET status=$2,password_hash='',reviewed_at=now(),cloud_synced=true WHERE id=$1`,[item.id,value.action==='approve'?'approved':'rejected']);
    });
    return {saved:true};
  }
  throw new PublicError('Esta operación administrativa requiere completar su adaptación móvil.',503);
}
async function registration(value:any) {
  const normalized=rut(String(value.rut||''));
  const first=String(value.first_name||'').trim(),last=String(value.last_name||'').trim();
  requireValue(first&&last&&first.length<=150&&last.length<=150,'Completa tu nombre y apellido.');
  requireValue(typeof value.password==='string'&&value.password.length>=8&&value.password.length<=256&&value.password===value.confirm_password,'Comprueba la contraseña y su confirmación.');
  const chosen=await company(String(value.company_id));
  const found=await q(`SELECT 1 FROM ${central('companyaccount')} WHERE rut=$1 UNION ALL SELECT 1 FROM ${central('companyadminsetup')} WHERE rut=$1 UNION ALL SELECT 1 FROM ${central('userprofile')} WHERE rut=$1`,[normalized]);
  requireValue(!found.length,'Ya existe una cuenta con ese RUT.');
  const hash=await passwordHash(value.password),id=crypto.randomUUID();
  await db.begin(async tx=>{
    await tx.unsafe('SELECT pg_advisory_xact_lock(hashtextextended($1,0))',[normalized]);
    const pending=await tx.unsafe(`SELECT 1 FROM ${central('registrationrequest')} WHERE rut=$1 AND status='pending'`,[normalized]);
    requireValue(!pending.length,'Ya existe una solicitud pendiente para ese RUT.');
    if(chosen.id===LEGACY) {
      const submitted=await tx.unsafe('SELECT app_identity.submit_registration($1::uuid,$2,$3,$4,$5,now()) AS result',[id,normalized,first,last,hash]);
      requireValue(!submitted[0].result.error,submitted[0].result.error||'No se pudo registrar la solicitud.');
    }
    await tx.unsafe(`INSERT INTO ${central('registrationrequest')}(cloud_id,cloud_synced,company_id,first_name,last_name,rut,password_hash,status,created_at)
      VALUES($1::uuid,true,$2::uuid,$3,$4,$5,$6,'pending',now())`,[id,chosen.id,first,last,normalized,hash]);
  });
  return {message:'Solicitud enviada. Un administrador de tu empresa revisará el acceso.'};
}
function response(value:any,status=200) { return new Response(JSON.stringify(value),{status,headers:{'Content-Type':'application/json','Cache-Control':'no-store','X-Content-Type-Options':'nosniff'}}); }
Deno.serve(async(req:Request)=>{
  try {
    const url = new URL(req.url);
    const pathname=url.pathname.replace(/^.*\/mobile-api(?:-v2)?(?=\/|$)/,'').replace(/\/$/,'')||'/';
    if(pathname==='/health') return response({status:'ok',protocol:2,features:['inbox','maintenance-reports','account-administration','plan-edit-levels','plan-edit-sectors','maintenance-defects','defect-repairs','live-auto-save','sheet-delta','spare-parts','plan-tombstones']});
    if(pathname==='/auth/login'&&req.method==='POST') {
      const data=await body(req);
      requireValue(typeof data.identifier==='string'&&typeof data.password==='string'&&data.password.length<=256,'Ingresa usuario y contraseña.');
      const limit=await digest((req.headers.get('x-forwarded-for')||'unknown')+'/'+data.identifier);
      const count=await q(`INSERT INTO app_mobile.rate_limits(key,attempts,reset_at) VALUES($1,1,now()+interval '15 minutes') ON CONFLICT(key) DO UPDATE SET attempts=CASE WHEN app_mobile.rate_limits.reset_at<now() THEN 1 ELSE app_mobile.rate_limits.attempts+1 END,reset_at=CASE WHEN app_mobile.rate_limits.reset_at<now() THEN now()+interval '15 minutes' ELSE app_mobile.rate_limits.reset_at END RETURNING attempts`,[limit]);
      requireValue(count[0].attempts<=15,'Demasiados intentos. Espera unos minutos antes de volver a probar.',429);
      const user=await lookup(data.identifier);
      requireValue(await verifyPassword(data.password,user.password_hash),'Usuario o contraseña incorrectos, o cuenta inactiva.',401);
      return response(await issueSession(user));
    }
    if(pathname==='/auth/refresh'&&req.method==='POST') {
      const data=await body(req),hash=await digest(String(data.refresh_token||''));
      const rows=await q('SELECT * FROM app_mobile.sessions WHERE refresh_hash=$1 AND refresh_expires_at>now()',[hash]);
      requireValue(rows.length===1,'La sesión expiró. Inicia sesión nuevamente.',401);
      const user=await identity(rows[0].source,rows[0].source_key);
      requireValue(await digest(user.password_hash)===rows[0].credential_signature,'La cuenta cambió. Inicia sesión nuevamente.',401);
      const session=await issueSession(user);
      await q('DELETE FROM app_mobile.sessions WHERE id=$1::uuid',[rows[0].id]);
      return response(session);
    }
    if(pathname==='/registration/companies'&&req.method==='GET') {
      const rows=await q(`SELECT c.id::text,c.name FROM ${central('company')} c WHERE c.drive_ready AND c.status IN ('active','pending_storage') AND (c.id=$1::uuid OR EXISTS(SELECT 1 FROM ${central('companyadminsetup')} a WHERE a.company_id=c.id)) ORDER BY c.name`,[LEGACY]);
      return response({companies:rows});
    }
    if(pathname==='/registration/request'&&req.method==='POST') return response(await registration(await body(req)),201);
    const {user,session}=await authenticate(req);
    if(pathname==='/inbox'||pathname.startsWith('/inbox/')) {
      const uid=await userId(user);
      requireValue(uid,'La cuenta todavía no está disponible en el espacio de la empresa.',403);
      if(req.method==='GET') {
        if(pathname==='/inbox') return response(await inbox.snapshot(user,uid));
        if(pathname==='/inbox/changes') return response({changed:url.searchParams.get('revision')!==await inbox.revision(user,uid)});
        const repairPhoto=/^\/inbox\/repairs\/evidence\/(\d+)$/.exec(pathname);
        if(repairPhoto) return await repairs.evidence(user,uid,repairPhoto[1]);
        const photo=/^\/inbox\/evidence\/(\d+)\/([1-3])$/.exec(pathname);
        if(photo) return await inbox.evidence(user,uid,photo[1],Number(photo[2]));
      }
      if(req.method==='PUT') {
        const repairUpload=/^\/inbox\/repairs\/upload\/([0-9a-f-]+)\/([1-4])$/.exec(pathname);
        if(repairUpload) return response(await repairs.upload(user,repairUpload[1],Number(repairUpload[2]),req));
        const photo=/^\/inbox\/upload\/([0-9a-f-]+)\/([1-3])$/.exec(pathname);
        if(photo) return response(await inbox.upload(user,photo[1],Number(photo[2]),req));
      }
      if(req.method==='POST') {
        const repairSubmit=/^\/inbox\/repairs\/submit\/([0-9a-f-]+)$/.exec(pathname);
        if(repairSubmit) return response(await repairs.reserve(user,uid,repairSubmit[1],await body(req)));
        const repairConfirm=/^\/inbox\/repairs\/confirm\/([0-9a-f-]+)$/.exec(pathname);
        if(repairConfirm) return response(await repairs.confirm(user,uid,repairConfirm[1]));
        const repairReview=/^\/inbox\/repairs\/review\/([0-9a-f-]+)$/.exec(pathname);
        if(repairReview) return response(await repairs.review(user,uid,repairReview[1],await body(req)));
        const repairDecline=/^\/inbox\/repairs\/decline\/([0-9a-f-]+)$/.exec(pathname);
        if(repairDecline) return response(await repairs.decline(user,uid,repairDecline[1]));
        if(pathname==='/inbox/announce') {
          admin(user);
          return response(await inbox.announce(user,await body(req),await directory(user)));
        }
        const action=/^\/inbox\/(submit|decide|reply|dismiss)\/(\d+)$/.exec(pathname);
        if(action) {
          const value=await body(req);
          if(action[1]==='submit') return response(await inbox.reserve(user,uid,action[2],value));
          if(action[1]==='decide') return response(await inbox.decide(user,uid,action[2],value.decision));
          if(action[1]==='reply') return response(await inbox.reply(user,uid,action[2],value.message));
          return response(await inbox.dismiss(user,uid,action[2]));
        }
        const confirmDefect=/^\/inbox\/confirm-defect\/(\d+)$/.exec(pathname);
        if(confirmDefect) return response(await inbox.confirmDefect(user,uid,confirmDefect[1]));
        const confirm=/^\/inbox\/confirm\/([0-9a-f-]+)$/.exec(pathname);
        if(confirm) return response(await inbox.confirm(user,uid,confirm[1]));
      }
      throw new PublicError('Operación de notificaciones no disponible.',404);
    }
    if(pathname==='/repairs/history'&&req.method==='GET') {
      const uid=await userId(user);
      requireValue(uid,'La cuenta todavía no está disponible en el espacio de la empresa.',403);
      return response(await repairs.history(user,uid));
    }
    const repairHistoryDelete=/^\/repairs\/history\/([0-9a-f-]+)\/delete$/.exec(pathname);
    if(repairHistoryDelete&&req.method==='POST') {
      const uid=await userId(user);
      requireValue(uid,'La cuenta todavía no está disponible en el espacio de la empresa.',403);
      return response(await repairs.deleteHistory(user,uid,repairHistoryDelete[1],await body(req)));
    }
    if(pathname==='/auth/session') return response({user:publicUser(user),offline_until:Math.floor(Date.now()/1000)+86400});
    if(pathname==='/auth/password'&&req.method==='POST') return response(await changePassword(user,await body(req)));
    if(pathname==='/directory'&&req.method==='GET') {
      const members=await directory(user);
      const users=user.role==='administrator'?members:members.map(({rut:_r,rut_is_test:_t,...safe}:any)=>safe);
      const categories=await q(`SELECT id::text,name,maintenance_required FROM ${table(tenant(user),'mobileApp_buttoncategory')} ORDER BY name`);
      return response({users,categories});
    }
    if(pathname==='/spare-parts'&&req.method==='GET') {
      const uid=await userId(user);
      requireValue(uid,'La cuenta todavía no está disponible en el espacio de la empresa.',403);
      return response(await spareParts.list(user,Object.fromEntries(url.searchParams.entries())));
    }
    if(pathname==='/spare-parts/manage'&&req.method==='POST') {
      const uid=await userId(user);
      requireValue(uid,'La cuenta todavía no está disponible en el espacio de la empresa.',403);
      return response(await spareParts.manage(user,uid,await body(req)));
    }
    const spareAdjust=/^\/spare-parts\/(\d+)\/adjust$/.exec(pathname);
    if(spareAdjust&&req.method==='POST') {
      const uid=await userId(user);
      requireValue(uid,'La cuenta todavía no está disponible en el espacio de la empresa.',403);
      return response(await spareParts.adjust(user,uid,spareAdjust[1],await body(req)));
    }
    const spareMoves=/^\/spare-parts\/(\d+)\/movements$/.exec(pathname);
    if(spareMoves&&req.method==='GET') {
      const uid=await userId(user);
      requireValue(uid,'La cuenta todavía no está disponible en el espacio de la empresa.',403);
      return response(await spareParts.movements(user,spareMoves[1]));
    }
    if(pathname==='/auth/logout'&&req.method==='POST') {await q('DELETE FROM app_mobile.sessions WHERE id=$1::uuid',[session.id]);return response({logged_out:true});}
    if(pathname==='/projects'&&req.method==='GET') return response(await projectsWithMeta(user,{verifyDrive:url.searchParams.get('refresh')==='1'||url.searchParams.get('verify')==='1'}));
    if(pathname==='/catalog'&&req.method==='GET') return response(await pieceCatalog(user));
    const edit=/^\/projects\/([A-Za-z0-9_-]+)\/permissions$/.exec(pathname);
    if(edit&&['GET','POST'].includes(req.method)) return response(await editGrants(user,edit[1],req));
    const metadata=/^\/projects\/([A-Za-z0-9_-]+)\/metadata$/.exec(pathname);
    if(metadata&&req.method==='GET')return response(await projectMetadata(user,metadata[1]));
    const sheetsDelta=/^\/projects\/([A-Za-z0-9_-]+)\/sheets-delta$/.exec(pathname);
    if(sheetsDelta&&req.method==='POST')return response(await projectSheetsDelta(user,sheetsDelta[1],await body(req)));
    const live=/^\/projects\/([A-Za-z0-9_-]+)\/live$/.exec(pathname);
    if(live&&req.method==='GET')return response(await liveState(user,live[1]));
    const autoSaveRoute=/^\/projects\/([A-Za-z0-9_-]+)\/auto-save$/.exec(pathname);
    if(autoSaveRoute&&req.method==='POST')return response(await setAutoSave(user,autoSaveRoute[1],await body(req)));
    if(/^\/projects\/[A-Za-z0-9_-]+$/.test(pathname)&&req.method==='GET') return response(await project(user,pathname.split('/')[2],{versionOnly:url.searchParams.get('meta')==='version'}));
    if(/^\/projects\/[A-Za-z0-9_-]+$/.test(pathname)&&req.method==='DELETE') return response(await publications.remove(user,pathname.split('/')[2],await body(req)));
    if(pathname.startsWith('/files/')&&req.method==='GET') {
      const id=pathname.split('/')[2];await permittedFile(user,id);
      const headers:any={};if(req.headers.get('range'))headers.Range=req.headers.get('range');
      const file=await drive(user,'/files/'+id+'?alt=media',{headers});
      requireValue(file.ok,'No se pudo recuperar el documento.',file.status===404?404:503);
      const outgoing=new Headers({'Cache-Control':'private, no-store','Content-Type':file.headers.get('content-type')||'application/octet-stream'});
      for(const name of ['content-range','content-length','accept-ranges'])if(file.headers.get(name))outgoing.set(name,file.headers.get(name)!);
      return new Response(file.body,{status:file.status,headers:outgoing});
    }
    if(pathname==='/publications/begin'&&req.method==='POST')return response(await publications.begin(user,await body(req)));
    const transfer=/^\/publications\/([0-9a-f-]+)\/upload\/(source|workbook|archive|catalog)$/.exec(pathname);
    if(transfer&&req.method==='PUT')return response(await publications.upload(user,transfer[1],transfer[2],req));
    if(transfer&&req.method==='GET')return response(await publications.uploadStatus(user,transfer[1],transfer[2]));
    if(pathname==='/publications/commit'&&req.method==='POST')return response(await publications.commit(user,await body(req)));
    const abort=/^\/publications\/([0-9a-f-]+)\/abort$/.exec(pathname);
    if(abort&&req.method==='POST')return response(await publications.abort(user,abort[1]));
    if(pathname==='/administration'||pathname.startsWith('/administration/'))return response(await administration(user,pathname.slice('/administration'.length).replace(/^\//,''),req));
    throw new PublicError('Operación no disponible.',404);
  } catch(error) {
    if(error instanceof PublicError)return response({error:error.message},error.status);
    console.error('mobile-api failure',error instanceof Error?error.name:'unknown',error?.code||'',error?.constraint||error?.constraint_name||'');
    return response({error:'No se pudo completar la operación compartida. Tus documentos locales se conservan.'},503);
  }
});
