/* Canonical PDF/XLSX publication. OAuth credentials and upload URLs stay here. */
import {purgeTenantPlan} from './tenant_cleanup.mjs';
export function createPublications(d) {
  const {q,db,table,mirror,tenant,project,projects,findProject,canEdit,drive,credentials,requireValue:check,PublicError,digest,repairs,computeMetadataRevision,spareParts=null,liveState=null}=d;
  const fields='id,name,size,md5Checksum,sha256Checksum,parents,modifiedTime,version,trashed,appProperties';
  const MULTIPART_LIMIT=4*1024*1024;
  const uuid=value=>typeof value==='string'&&/^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(value);
  async function metadata(user,id) {
    const r=await drive(user,'/files/'+id+'?fields='+fields);
    check(r.ok,'El archivo original ya no está disponible.',r.status===404?404:503);
    return r.json();
  }
  async function ownedOperation(user,id) {
    check(uuid(id),'Identificación de operación no válida.');
    const rows=await q('SELECT * FROM app_mobile.operations WHERE id=$1::uuid AND company_id=$2::uuid AND principal_id=$3',[id,user.company_id,user.principal_id]);
    check(rows.length===1,'La operación no pertenece a esta cuenta.',404);
    check(rows[0].state!=='conflict','El proyecto cambió en la nube o la subida expiró. Tu copia local se conserva.',409);
    return rows[0];
  }
  async function reserve(user,id,key,kind,base,payload,supersedesId=null) {
    if(supersedesId&&uuid(supersedesId)&&supersedesId!==id) {
      await q("UPDATE app_mobile.operations SET state='conflict' WHERE id=$1::uuid AND company_id=$2::uuid AND principal_id=$3 AND entity=$4 AND kind='project' AND state IN ('reserved','uploaded')",[supersedesId,user.company_id,user.principal_id,key]);
    }
    await q("UPDATE app_mobile.operations SET state='conflict' WHERE company_id=$1::uuid AND entity=$2 AND expires_at<now() AND state IN ('reserved','uploaded')",[user.company_id,key]);
    try {
      await q('INSERT INTO app_mobile.operations(id,company_id,principal_id,entity,kind,base_revision,payload) VALUES($1::uuid,$2::uuid,$3,$4,$5,$6,$7::jsonb)',[id,user.company_id,user.principal_id,key,kind,base,db.json(payload)]);
    } catch(error) {
      if(error.code==='23505')throw new PublicError('Este proyecto tiene otra operación en curso. Se reintentará automáticamente.',423);
      throw error;
    }
  }
  function validate(value) {
    check(value.protocol===2,'Actualiza la aplicación local para publicar este proyecto.',409);
    check(uuid(value.operation_id)&&typeof value.project_key==='string'&&/^[A-Za-z0-9_-]{1,80}$/.test(value.project_key),'Identificación de publicación no válida.');
    const m=value.manifest;
    check(value.kind==='pdf'&&m?.kind==='pdf'&&m.format==='motor-plan-project'&&m.version===3,'La publicación requiere un proyecto PDF compatible.');
    check(typeof m.name==='string'&&m.name.trim()&&m.name.length<=255,'El nombre del proyecto no es válido.');
    check(Array.isArray(m.sheets)&&m.sheets.length>0&&m.sheets.length<=5001&&Array.isArray(m.markers)&&m.markers.length<=5000,'El índice de hojas o botones no es válido.');
    const names=new Set();
    for(const sheet of m.sheets) {
      check(typeof sheet.name==='string'&&sheet.name.length>0&&sheet.name.length<=31&&!names.has(sheet.name),'Una hoja es inválida o está repetida.');names.add(sheet.name);
      check(typeof sheet.is_listing==='boolean'&&typeof sheet.is_primary==='boolean'&&Number.isInteger(sheet.listing_order),'El tipo de hoja no es válido.');
    }
    check(['template','imported'].includes(m.workbook_mode)&&Array.isArray(m.sectors||[])&&(m.sectors||[]).length<=200,'La configuración del proyecto no es válida.');
    if(value.edit_sector_id!==undefined)
      check(uuid(value.edit_sector_id)&&m.sectors?.some(sector=>sector.id===value.edit_sector_id),'El sector autorizado no está en el plano.',403);
    check(Array.isArray(value.pages)&&value.pages.length>0&&value.pages.length<=1000,'Las páginas del PDF no son válidas.');
    for(const b of m.markers)check(Number.isInteger(b.page)&&b.page>0&&b.page<=value.pages.length&&Number.isFinite(b.x)&&b.x>=0&&b.x<=1&&Number.isFinite(b.y)&&b.y>=0&&b.y<=1&&typeof b.sheet==='string'&&(!b.sheet||names.has(b.sheet)),'Un botón apunta a una página o ficha inexistente.');
    for(const role of ['source','workbook'])check(Number.isSafeInteger(value.files?.[role]?.size)&&value.files[role].size>0&&value.files[role].size<=(role==='source'?20:100)*1024*1024&&/^[a-f0-9]{32}$/.test(value.files[role].md5)&&/^[a-f0-9]{64}$/.test(value.files[role].sha256),'El tamaño o la verificación del archivo no es válido.');
  }
  async function begin(user,value) {
    check(['worker','administrator'].includes(user.role),'No tienes permiso para guardar planos.',403);
    const {supersedes_operation_id:supersedesId,...canonicalValue}=value;
    if(supersedesId!==undefined) check(uuid(supersedesId),'Identificación de operación previa no válida.');
    validate(canonicalValue);
    const fingerprint=await digest(JSON.stringify(canonicalValue));
    const prior=await q('SELECT * FROM app_mobile.operations WHERE id=$1::uuid',[canonicalValue.operation_id]);
    if(prior.length) {
      const op=await ownedOperation(user,canonicalValue.operation_id);
      check(op.kind==='project'&&op.payload.request_hash===fingerprint,'La operación ya tiene otro contenido. Guarda nuevamente el plano.',409);
      return op.state==='committed'?{committed:true,receipt:op.receipt}:{operation_id:op.id,resumed:true};
    }
    let existing;
    if(findProject) existing=await findProject(user,canonicalValue.project_key);
    else {
      const listed=(await projects(user)).find(p=>p.projectKey===canonicalValue.project_key);
      existing=listed?await project(user,listed.id,{versionOnly:true}):null;
    }
    if(existing) {
      const allowed=existing.edit_level!==undefined
        ?(existing.edit_level==='sector'?Boolean(existing.edit_sector_id)&&existing.edit_sector_id===canonicalValue.edit_sector_id:existing.edit_level!==null)
        :await canEdit(user,canonicalValue.project_key,existing.owner_username,canonicalValue.edit_sector_id);
      check(allowed,'El permiso de edición cambió. Se conserva tu copia local.',403);
      check(canonicalValue.base_revision===existing.revision||canonicalValue.base_revision===existing.legacy_revision,'El proyecto cambió en la nube. Se conserva tu copia local para revisar los cambios.',409);
      if(canonicalValue.base_metadata_revision&&existing.metadata_revision&&canonicalValue.base_metadata_revision!==existing.metadata_revision) {
        throw new PublicError('El proyecto cambió en la nube. Se conserva tu copia local para revisar los cambios.',409);
      }
      check(existing.sourceMetadata.md5Checksum===canonicalValue.files.source.md5&&Number(existing.sourceMetadata.size)===canonicalValue.files.source.size,'El PDF original cambió. Importa el nuevo PDF como otro proyecto.',409);
    } else check(!canonicalValue.base_revision,'El proyecto fue eliminado de la nube. Tu copia local se conserva.',409);
    const owner=existing?(existing.owner_username||'remote-owner-unknown'):user.username;
    check(matchingOwner(canonicalValue.manifest.owner_username,owner),'El propietario del plano no coincide con su registro.',403);
    const payload={...canonicalValue,request_hash:fingerprint,owner_username:owner,existing};
    if(canonicalValue.metadata_only===true) {
      check(existing,'El proyecto fue eliminado de la nube. Tu copia local se conserva.',409);
      check(existing.workbookMetadata&&existing.workbookMetadata.md5Checksum===canonicalValue.files.workbook.md5&&Number(existing.workbookMetadata.size)===canonicalValue.files.workbook.size,
        'El proyecto cambió en la nube. Se conserva tu copia local para revisar los cambios.',409);
      const schema=tenant?tenant(user):mirror(user);
      const [hasPdfTbl]=await q("SELECT 1 FROM information_schema.tables WHERE table_schema=$1 AND table_name='mobileApp_pdfplan'",[schema]);
      if(hasPdfTbl) {
        const [hasSavedTbl]=await q("SELECT 1 FROM information_schema.tables WHERE table_schema=$1 AND table_name='mobileApp_savedproject'",[schema]);
        const [tenantRow]=await q(`SELECT COALESCE(source,'') AS source${hasSavedTbl?`, EXISTS(SELECT 1 FROM ${table(schema,'mobileApp_savedproject')} sp WHERE sp.pdf_plan_id=p.id) AS has_saved`:', false AS has_saved'}
          FROM ${table(schema,'mobileApp_pdfplan')} p WHERE cloud_key=$1 OR (cloud_origin=$2 AND draft_of_id IS NULL)
          ORDER BY (cloud_key=$1) DESC, id DESC LIMIT 1`,[canonicalValue.project_key,existing.sourceMetadata.id]);
        if(!tenantRow||(!tenantRow.source&&!tenantRow.has_saved)) {
          return {require_workbook:true};
        }
      }
      const files={source:existing.sourceMetadata,workbook:existing.workbookMetadata};
      const revision=await pairRevision(canonicalValue.project_key,files.source,files.workbook);
      const op={id:canonicalValue.operation_id,entity:canonicalValue.project_key,payload};
      const receipt=await commitTransaction(user,op,files,revision,{insertCommittedOp:true,supersedesId});
      return {committed:true,receipt};
    }
    await reserve(user,canonicalValue.operation_id,canonicalValue.project_key,'project',canonicalValue.base_revision||'',payload,supersedesId);
    return {operation_id:canonicalValue.operation_id};
  }
  function matchingOwner(actual,expected){return actual===expected;}
  function existingSource(op,role) {
    return role==='source'?op.payload.existing?.sourceMetadata:null;
  }
  async function saveUpload(id,role,state) {
    await q("UPDATE app_mobile.operations SET uploads=jsonb_set(uploads,$2::text[],$3::jsonb),expires_at=now()+interval '20 minutes' WHERE id=$1::uuid",[id,[role],db.json(state)]);
  }
  async function uploadStatus(user,id,role) {
    const op=await ownedOperation(user,id),declared=op.payload.files?.[role];
    check(op.kind==='project'&&['source','workbook'].includes(role)&&declared,'Archivo ajeno a esta publicación.');
    if(op.state==='committed')return {offset:declared.size,committed:true};
    if(existingSource(op,role))return {offset:declared.size};
    let state=op.uploads[role];
    if(!state)return {offset:0};
    if(state.file)return {offset:declared.size};
    const r=await drive(user,state.url,{method:'PUT',headers:{'Content-Range':'bytes */'+declared.size,'Content-Length':'0'}});
    if(r.status===404) {
      // Recover a lost final response before starting a new upload session.
      let current=null;
      try {current=await metadata(user,state.target_id);} catch(error){if(error.status!==404)throw error;}
      if(current?.md5Checksum===declared.md5&&current.appProperties?.mobileOperation===id)state={...state,file:current,offset:declared.size};
      else {delete state.url;state.offset=0;}
    } else if(r.status===308)state.offset=Number(/bytes=0-(\d+)/.exec(r.headers.get('range')||'')?.[1]||-1)+1;
    else {
      check(r.ok,'No se pudo comprobar el bloque de subida. Se reintentará.',503);
      const file=await r.json();check(file.md5Checksum===declared.md5&&Number(file.size)===declared.size,'La verificación de la subida no coincide.',409);
      state={...state,file,offset:declared.size};
    }
    await saveUpload(id,role,state);return {offset:state.offset};
  }
  async function upload(user,id,role,req) {
    const op=await ownedOperation(user,id),declared=op.payload.files?.[role];
    check(op.kind==='project'&&['source','workbook'].includes(role)&&declared,'Archivo ajeno a esta publicación.');
    if(op.payload.edit_sector_id)
      check(await canEdit(user,op.entity,op.payload.owner_username,op.payload.edit_sector_id),'El sector autorizado cambió. Se conserva tu copia local.',403);
    if(existingSource(op,role)||op.uploads[role]?.file)return {offset:declared.size};
    const match=/^bytes (\d+)-(\d+)\/(\d+)$/.exec(req.headers.get('content-range')||'');
    check(match&&Number(match[3])===declared.size&&Number(match[2])>=Number(match[1])&&Number(match[2])<declared.size&&Number(match[2])-Number(match[1])+1<=MULTIPART_LIMIT,'Bloque de subida no válido.');
    const start=Number(match[1]),end=Number(match[2]);
    let state=op.uploads[role]||{};
    const singleShot=!state.url&&start===0&&end+1===declared.size&&declared.size<=MULTIPART_LIMIT;
    if(singleShot) {
      const {folders}=await credentials(user);
      const existing=op.payload.existing,target=role==='workbook'?existing?.workbook:null;
      const opAgeMs=op.created_at?Date.now()-Date.parse(op.created_at):NaN;
      if(existing&&!(Number.isFinite(opAgeMs)&&opAgeMs>=0&&opAgeMs<15000)) {
        const current=await project(user,existing.id,{versionOnly:true});
        check(current.revision===existing.revision,'El proyecto cambió antes de iniciar la subida. Se conserva tu copia local.',409);
      }
      const bytes=await boundedBody(req,declared.size);
      let targetId=state.target_id||target;
      if(!targetId) {
        const ids=await drive(user,'/files/generateIds?count=1&space=drive&type=files');check(ids.ok,'No se pudo preparar el archivo de destino.',503);
        targetId=(await ids.json()).ids[0];
        state.target_id=targetId;await saveUpload(id,role,state);
      }
      const stem=op.payload.name.replace(/\.(pdf|xlsx)$/i,'').slice(0,240)||'Plano';
      const info={
        name:stem+(role==='source'?'.pdf':'.xlsx'),
        appProperties:target
          ?{mobileOperation:id,associationKey:op.entity,localRecordKey:op.entity+(role==='workbook'?'_xlsx':'')}
          :{mobileOperation:id},
      };
      if(!target) {info.id=targetId;info.parents=[role==='source'?folders.pdf:folders.excel];}
      const mime=role==='source'?'application/pdf':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';
      const boundary='planos-'+crypto.randomUUID();
      const body=new Blob([
        `--${boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n${JSON.stringify(info)}\r\n--${boundary}\r\nContent-Type: ${mime}\r\n\r\n`,
        bytes,
        `\r\n--${boundary}--\r\n`,
      ]);
      const r=await drive(user,'https://www.googleapis.com/upload/drive/v3/files'+(target?'/'+target:'')+'?uploadType=multipart&fields='+fields,{
        method:target?'PATCH':'POST',
        headers:{'Content-Type':'multipart/related; boundary='+boundary},
        body,
      });
      check(r.ok,'No se pudo completar el bloque de subida. Se reintentará sin perder el documento local.',503);
      const file=await r.json();check(Number(file.size)===declared.size&&file.md5Checksum===declared.md5,'La verificación del archivo subido no coincide.',409);
      state={...state,target_id:targetId,file,offset:declared.size};
      await saveUpload(id,role,state);return {offset:state.offset};
    }
    if(!state.url) {
      check(start===0,'Consulta el bloque confirmado antes de reanudar.',409);
      const {folders}=await credentials(user);
      const existing=op.payload.existing,target=role==='workbook'?existing?.workbook:null;
      const opAgeMs=op.created_at?Date.now()-Date.parse(op.created_at):NaN;
      if(existing&&!(Number.isFinite(opAgeMs)&&opAgeMs>=0&&opAgeMs<15000)) {
        const current=await project(user,existing.id,{versionOnly:true});
        check(current.revision===existing.revision,'El proyecto cambió antes de iniciar la subida. Se conserva tu copia local.',409);
      }
      let targetId=state.target_id||target;
      if(!targetId) {
        const ids=await drive(user,'/files/generateIds?count=1&space=drive&type=files');check(ids.ok,'No se pudo preparar el archivo de destino.',503);
        targetId=(await ids.json()).ids[0];
        state.target_id=targetId;await saveUpload(id,role,state);
      }
      const stem=op.payload.name.replace(/\.(pdf|xlsx)$/i,'').slice(0,240)||'Plano';
      const info={name:stem+(role==='source'?'.pdf':'.xlsx'),appProperties:{mobileOperation:id}};
      if(!target) {info.id=targetId;info.parents=[role==='source'?folders.pdf:folders.excel];}
      const mime=role==='source'?'application/pdf':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';
      const r=await drive(user,'https://www.googleapis.com/upload/drive/v3/files'+(target?'/'+target:'')+'?uploadType=resumable&fields='+fields,{
        method:target?'PATCH':'POST',headers:{'Content-Type':'application/json','X-Upload-Content-Type':mime,'X-Upload-Content-Length':String(declared.size)},body:JSON.stringify(info)});
      check(r.ok,'No se pudo iniciar la transferencia. Revisa el permiso de almacenamiento de esta empresa.',503);
      const url=r.headers.get('location');check(url?.startsWith('https://www.googleapis.com/'),'Destino de subida no válido.',503);
      state={...state,url,target_id:targetId,offset:0};await saveUpload(id,role,state);
    }
    check(start===(state.offset||0),'La transferencia debe continuar desde el bloque confirmado.',409);
    const bytes=await boundedBody(req,end-start+1);
    const r=await drive(user,state.url,{method:'PUT',headers:{'Content-Type':'application/octet-stream','Content-Range':req.headers.get('content-range'),'Content-Length':String(bytes.length)},body:bytes});
    if(r.status===308)state.offset=Number(/bytes=0-(\d+)/.exec(r.headers.get('range')||'')?.[1]||-1)+1;
    else {
      check(r.ok,'No se pudo completar el bloque de subida. Se reintentará sin perder el documento local.',503);
      const file=await r.json();check(Number(file.size)===declared.size&&file.md5Checksum===declared.md5,'La verificación del archivo subido no coincide.',409);
      state={...state,file,offset:declared.size};
    }
    await saveUpload(id,role,state);return {offset:state.offset};
  }
  async function boundedBody(req,length) {
    const reader=req.body?.getReader();check(reader,'El bloque de archivo está vacío.');
    const parts=[];let total=0;
    while(true){const {done,value}=await reader.read();if(done)break;total+=value.length;if(total>length){await reader.cancel();throw new PublicError('El bloque excede su tamaño declarado.',413);}parts.push(value);}
    check(total===length,'El bloque se recibió incompleto.');
    const bytes=new Uint8Array(total);let at=0;for(const value of parts){bytes.set(value,at);at+=value.length;}return bytes;
  }
  async function commitTransaction(user,op,files,revision,{insertCommittedOp=false,supersedesId=null}={}) {
    const m=op.payload.manifest,schema=mirror(user),{folders}=await credentials(user);
    const receipt={id:files.source.id,projectKey:op.entity,revision,name:op.payload.name,kind:'pdf',files,source:files.source.id,workbook:files.workbook.id,owner_username:op.payload.owner_username};
    try {
      await db.begin(async tx=>{
        await tx.unsafe('SELECT pg_advisory_xact_lock(hashtextextended($1,0))',[user.company_id+'/'+op.entity]);
        const existing=op.payload.existing;
        const current=await tx.unsafe(`SELECT p.drive_file_id,w.drive_file_id AS workbook FROM ${table(schema,'pdf_plans')} p LEFT JOIN ${table(schema,'workbook_documents')} w ON w.id=p.workbook_id WHERE p.association_key=$1`,[op.entity]);
        check(!existing||current.some(r=>r.drive_file_id===existing.source&&r.workbook===existing.workbook),'El registro del proyecto cambió durante la subida.',409);
        const wb=(await tx.unsafe(`INSERT INTO ${table(schema,'workbook_documents')}(company_id,association_key,name,file_format,plan_mode,drive_file_id,drive_folder_id,size_bytes,drive_stream_url,revision,is_motor)
          VALUES(1,$1,$2,'xlsx',$3,$4,$5,$6,$7,1,false) ON CONFLICT(drive_file_id) DO UPDATE SET name=EXCLUDED.name,association_key=EXCLUDED.association_key,plan_mode=EXCLUDED.plan_mode,size_bytes=EXCLUDED.size_bytes,revision=${table(schema,'workbook_documents')}.revision+1,updated_at=CURRENT_TIMESTAMP RETURNING id`,
          [op.entity,files.workbook.name,m.workbook_mode,files.workbook.id,folders.excel,op.payload.files.workbook.size,mediaUrl(files.workbook.id)]))[0];
        const pdf=(await tx.unsafe(`INSERT INTO ${table(schema,'pdf_plans')}(company_id,association_key,name,drive_file_id,drive_folder_id,size_bytes,pages_data,drive_stream_url,drive_preview_url,workbook_id,listing_id,display_settings)
          VALUES(1,$1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb) ON CONFLICT(drive_file_id) DO UPDATE SET name=EXCLUDED.name,association_key=EXCLUDED.association_key,size_bytes=EXCLUDED.size_bytes,pages_data=EXCLUDED.pages_data,workbook_id=EXCLUDED.workbook_id,listing_id=EXCLUDED.listing_id,display_settings=EXCLUDED.display_settings RETURNING id`,
          [op.entity,op.payload.name,files.source.id,folders.pdf,op.payload.files.source.size,JSON.stringify(op.payload.pages),mediaUrl(files.source.id),'https://drive.google.com/file/d/'+files.source.id+'/preview',wb.id,m.listing?wb.id:null,db.json(m.display_settings||{})]))[0];
        await tx.unsafe(`DELETE FROM ${table(schema,'plan_workbook_sheets')} WHERE workbook_id=$1`,[wb.id]);
        for(let offset=0;offset<m.sheets.length;offset+=100) {
          const chunk=m.sheets.slice(offset,offset+100);
          const args=[];
          const tuples=chunk.map(s=>{
            const base=args.length;
            args.push(wb.id,s.name,s.is_listing,s.is_primary,!!s.is_protected,s.listing_order,s.origin_uuid||null);
            return `($${base+1},$${base+2},$${base+3},$${base+4},$${base+5},$${base+6},$${base+7})`;
          });
          await tx.unsafe(`INSERT INTO ${table(schema,'plan_workbook_sheets')}(workbook_id,name,is_listing,is_primary,is_protected,listing_order,origin_uuid) VALUES ${tuples.join(',')}`,args);
        }
        await tx.unsafe(`LOCK TABLE ${table(schema,'pdf_markers')} IN SHARE ROW EXCLUSIVE MODE`);
        await tx.unsafe(`SELECT setval(pg_get_serial_sequence($1,'id'),GREATEST(COALESCE((SELECT max(id) FROM ${table(schema,'pdf_markers')}),0)+1,1),false)`,[schema+'.pdf_markers']);
        await tx.unsafe(`DELETE FROM ${table(schema,'pdf_markers')} WHERE plan_id=$1`,[pdf.id]);
        await tx.unsafe(`DELETE FROM ${table(schema,'workbook_button_description_refs')} WHERE workbook_id=$1`,[wb.id]);
        const categoryPairs=new Map();
        for(const b of m.markers) {
          if(uuid(b.category_id)&&typeof b.category_name==='string') {
            const k=`${String(b.category_id).toLowerCase()}|${b.category_name.toLowerCase()}`;
            if(!categoryPairs.has(k))categoryPairs.set(k,{id:b.category_id,name:b.category_name});
          }
        }
        const catById=new Map(),catByName=new Map();
        if(categoryPairs.size) {
          const uniqueCats=[...categoryPairs.values()];
          const insArgs=[];
          const insTuples=uniqueCats.map(c=>{const base=insArgs.length;insArgs.push(c.id,c.name);return `($${base+1}::uuid,$${base+2})`;});
          await tx.unsafe(`INSERT INTO ${table(schema,'button_categories')}(id,name) VALUES ${insTuples.join(',')} ON CONFLICT DO NOTHING`,insArgs);
          const ids=[...new Set(uniqueCats.map(c=>c.id))];
          const names=[...new Set(uniqueCats.map(c=>c.name.toLowerCase()))];
          const foundCats=await tx.unsafe(`SELECT id::text AS id, lower(name) AS lname FROM ${table(schema,'button_categories')} WHERE id = ANY($1::uuid[]) OR lower(name) = ANY($2::text[])`,[ids,names]);
          for(const row of foundCats) {
            if(row?.id)catById.set(String(row.id).toLowerCase(),row.id);
            if(typeof row?.lname==='string')catByName.set(row.lname.toLowerCase(),row.id);
          }
        }
        const descRefs=[];
        for(let offset=0;offset<m.markers.length;offset+=100) {
          const chunk=m.markers.slice(offset,offset+100);
          const args=[];
          const tuples=chunk.map((b,ci)=>{
            const index=offset+ci;
            let category=null;
            if(uuid(b.category_id)&&typeof b.category_name==='string') {
              category=catById.get(String(b.category_id).toLowerCase())||catByName.get(b.category_name.toLowerCase())||null;
            }
            if(b.descriptions?.length)descRefs.push([wb.id,index,'drive:'+files.workbook.id+'#markers/'+index+'/descriptions']);
            const base=args.length;
            args.push(pdf.id,b.page,b.x,b.y,b.label||'',b.sheet,b.sheet?wb.id:null,category,!!b.has_area,b.area_radius_x??null,b.area_radius_y??null,b.area_color||'rgba(59, 130, 246, 0.25)',b.area_shape||'ellipse',b.button_color||'',!!b.show_description,!!b.piece_source,b.button_scale??1);
            return `($${base+1},$${base+2},$${base+3},$${base+4},$${base+5},$${base+6},$${base+7},$${base+8}::uuid,$${base+9},$${base+10},$${base+11},$${base+12},$${base+13},$${base+14},$${base+15},$${base+16},$${base+17})`;
          });
          await tx.unsafe(`INSERT INTO ${table(schema,'pdf_markers')}(plan_id,page,x,y,label,sheet_name,workbook_id,category_id,has_area,area_radius_x,area_radius_y,area_color,area_shape,button_color,show_description,piece_source,button_scale) VALUES ${tuples.join(',')}`,args);
        }
        for(let offset=0;offset<descRefs.length;offset+=200) {
          const chunk=descRefs.slice(offset,offset+200);
          const args=[];
          const tuples=chunk.map(ref=>{const base=args.length;args.push(ref[0],ref[1],ref[2]);return `($${base+1},$${base+2},$${base+3})`;});
          await tx.unsafe(`INSERT INTO ${table(schema,'workbook_button_description_refs')}(workbook_id,button_index,description_ref) VALUES ${tuples.join(',')}`,args);
        }
        await tx.unsafe(`INSERT INTO ${table(schema,'saved_projects')}(company_id,association_key,name,pdf_plan_id,workbook_id,pdf_drive_file_id,excel_drive_file_id) VALUES(1,$1,$2,$3,$4,$5,$6)
          ON CONFLICT(company_id,association_key) DO UPDATE SET name=EXCLUDED.name,pdf_plan_id=EXCLUDED.pdf_plan_id,workbook_id=EXCLUDED.workbook_id,pdf_drive_file_id=EXCLUDED.pdf_drive_file_id,excel_drive_file_id=EXCLUDED.excel_drive_file_id,saved_at=CURRENT_TIMESTAMP`,[op.entity,op.payload.name,pdf.id,wb.id,files.source.id,files.workbook.id]);
        await tx.unsafe(`DELETE FROM ${table(schema,'pdf_plans')} WHERE association_key=$1 AND id<>$2`,[op.entity,pdf.id]);
        let tenantPlanId=null;
        if(repairs) tenantPlanId=await repairs.syncPublishedProject(user,tx,op,files,revision);
        if(computeMetadataRevision) {
          const metaRev=await computeMetadataRevision(user,tx,{tenantPlanId,mirrorPlanId:pdf.id});
          if(metaRev) receipt.metadata_revision=metaRev;
        }
        await tx.unsafe(`INSERT INTO app_mobile.projects(company_id,project_key,revision,name,kind,owner_username,manifest,files) VALUES($1::uuid,$2,$3::uuid,$4,'pdf',$5,$6::jsonb,$7::jsonb)
          ON CONFLICT(company_id,project_key) DO UPDATE SET revision=EXCLUDED.revision,name=EXCLUDED.name,manifest=EXCLUDED.manifest,files=EXCLUDED.files,updated_at=now(),deleted_at=NULL`,[user.company_id,op.entity,crypto.randomUUID(),op.payload.name,op.payload.owner_username,db.json(m),db.json(files)]);
        if(insertCommittedOp) {
          if(supersedesId&&uuid(supersedesId)&&supersedesId!==op.id) {
            await tx.unsafe("UPDATE app_mobile.operations SET state='conflict' WHERE id=$1::uuid AND company_id=$2::uuid AND principal_id=$3 AND entity=$4 AND kind='project' AND state IN ('reserved','uploaded')",[supersedesId,user.company_id,user.principal_id,op.entity]);
          }
          await tx.unsafe("UPDATE app_mobile.operations SET state='conflict' WHERE company_id=$1::uuid AND entity=$2 AND expires_at<now() AND state IN ('reserved','uploaded')",[user.company_id,op.entity]);
          await tx.unsafe("INSERT INTO app_mobile.operations(id,company_id,principal_id,entity,kind,base_revision,payload,state,receipt) VALUES($1::uuid,$2::uuid,$3,$4,'project',$5,$6::jsonb,'committed',$7::jsonb)",
            [op.id,user.company_id,user.principal_id,op.entity,op.payload.base_revision||'',db.json(op.payload),db.json(receipt)]);
        } else {
          await tx.unsafe("UPDATE app_mobile.operations SET state='committed',receipt=$2::jsonb WHERE id=$1::uuid",[op.id,db.json(receipt)]);
        }
      });
    } catch(error) {
      if(insertCommittedOp&&error.code==='23505')throw new PublicError('Este proyecto tiene otra operación en curso. Se reintentará automáticamente.',423);
      throw error;
    }
    if(typeof liveState==='function') {
      try {
        const ls=await liveState(user,op.entity);
        if(ls?.revision) {
          receipt.live_revision=ls.revision;
          receipt.content_revision=ls.content_revision||'';
        }
      } catch(_) {}
    }
    return receipt;
  }
  async function commit(user,value) {
    const op=await ownedOperation(user,value.operation_id);if(op.state==='committed')return op.receipt;
    check(op.kind==='project','Tipo de operación no válido.');
    check(await canEdit(user,op.entity,op.payload.owner_username,op.payload.edit_sector_id),'Ya no tienes permiso para publicar este plano.',403);
    const files={};
    await Promise.all(['source','workbook'].map(async role=>{
      const uploaded=existingSource(op,role)||op.uploads[role]?.file;
      check(uploaded,'La transferencia todavía no está completa.',409);
      const expected=op.payload.files[role];
      const alreadyVerified=Boolean(
        op.payload.existing
        && !uploaded.trashed
        && Number(uploaded.size)===expected.size
        && uploaded.md5Checksum===expected.md5
        && uploaded.appProperties?.associationKey===op.entity
      );
      if(alreadyVerified) {files[role]=uploaded;return;}
      const f=await metadata(user,uploaded.id);
      check(!f.trashed&&Number(f.size)===expected.size&&f.md5Checksum===expected.md5,'El archivo cambió durante la publicación. Tu copia local se conserva.',409);
      files[role]=f;
    }));
    // New files become visible to the PWA only once the complete pair exists.
    await Promise.all(['source','workbook'].map(async role=>{
      const props={...(files[role].appProperties||{}),associationKey:op.entity,localRecordKey:op.entity+(role==='workbook'?'_xlsx':''),mobileOperation:op.id};
      if(files[role].appProperties?.associationKey!==op.entity) {
        const r=await drive(user,'/files/'+files[role].id+'?fields='+fields,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({appProperties:props})});
        check(r.ok,'No se pudo confirmar la asociación de los archivos. Se reintentará.',503);files[role]=await r.json();
      }
    }));
    const revision=await pairRevision(op.entity,files.source,files.workbook);
    return commitTransaction(user,op,files,revision);
  }
  async function remove(user,id,value) {
    check(uuid(value.operation_id),'Identificación de eliminación no válida.');
    const prior=await q('SELECT * FROM app_mobile.operations WHERE id=$1::uuid',[value.operation_id]);
    let op;
    if(prior.length) {op=await ownedOperation(user,value.operation_id);check(op.kind==='delete'&&op.payload.id===id,'La operación corresponde a otro proyecto.',409);if(op.state==='committed')return op.receipt;}
    const item=op?.payload.item||await project(user,id);
    check(Boolean(user.primary_administrator || user.can_delete_plans),'Solo el administrador principal o los usuarios autorizados pueden eliminar planos.',403);
    if(!op) {
      check(!value.base_revision||value.base_revision===item.revision,'El proyecto cambió. Revisa la versión actual antes de eliminarlo.',409);
      // An explicit deletion may cancel this same account's unfinished save.
      // Other accounts' live publications retain their lease and block removal.
      await q("UPDATE app_mobile.operations SET state='conflict' WHERE company_id=$1::uuid AND entity=$2 AND principal_id=$3 AND kind='project' AND state IN ('reserved','uploaded')",[user.company_id,item.projectKey,user.principal_id]);
      await reserve(user,value.operation_id,item.projectKey,'delete',item.revision,{id,item});op=await ownedOperation(user,value.operation_id);
    }
    const ids=[item.source,item.workbook].filter(Boolean);
    for(const fileId of ids) {
      try {
        const meta=await metadata(user,fileId);
        if(meta?.appProperties?.associationKey && meta.appProperties.associationKey!==item.projectKey) {
          throw new PublicError('El archivo en Drive pertenece a otro proyecto.',409);
        }
      } catch(error) {
        if(error?.status===404) continue;
        throw error;
      }
    }
    for(const fileId of ids) {
      const r=await drive(user,'/files/'+fileId,{method:'DELETE'});
      check(r.ok||r.status===404,'No se pudo eliminar permanentemente un archivo del proyecto en Drive. Se conservará su registro.',503);
    }
    const receipt={deleted:true,projectKey:item.projectKey,cloud_key:item.projectKey,cloud_origin:item.source};
    await db.begin(async tx=>{
      await tx.unsafe('SELECT pg_advisory_xact_lock(hashtextextended($1,0))',[user.company_id+'/'+item.projectKey]);
      const schema=mirror(user);
      const tenantSchema=tenant ? tenant(user) : schema;
      const src=String(item.source||'').trim();
      const key=String(item.projectKey||'').trim();
      const wb=String(item.workbook||'').trim();
      if(src||key) {
        await tx.unsafe(`DELETE FROM ${table(schema,'saved_projects')} WHERE ($1 <> '' AND pdf_drive_file_id=$1) OR ($2 <> '' AND association_key=$2)`,[src,key]);
        await tx.unsafe(`DELETE FROM ${table(schema,'pdf_plans')} WHERE ($1 <> '' AND drive_file_id=$1) OR ($2 <> '' AND association_key=$2)`,[src,key]);
      }
      if(wb||key) {
        await tx.unsafe(`DELETE FROM ${table(schema,'workbook_documents')} WHERE (($1 <> '' AND drive_file_id=$1) OR ($2 <> '' AND association_key=$2)) AND NOT EXISTS(SELECT 1 FROM ${table(schema,'pdf_plans')} WHERE workbook_id=${table(schema,'workbook_documents')}.id OR listing_id=${table(schema,'workbook_documents')}.id) AND NOT EXISTS(SELECT 1 FROM ${table(schema,'pdf_markers')} WHERE workbook_id=${table(schema,'workbook_documents')}.id) AND NOT EXISTS(SELECT 1 FROM ${table(schema,'saved_motors')} WHERE workbook_id=${table(schema,'workbook_documents')}.id)`,[wb,key]);
      }
      await purgeTenantPlan(tx,table,tenantSchema,{projectKey:key,source:src,planName:item.name||'',user,spareParts});
      await tx.unsafe('DELETE FROM app_mobile.projects WHERE company_id=$1::uuid AND project_key=$2',[user.company_id,item.projectKey]);
      await tx.unsafe("DELETE FROM app_mobile.operations WHERE company_id=$1::uuid AND entity=$2 AND id<>$3::uuid",[user.company_id,item.projectKey,op.id]);
      await tx.unsafe("UPDATE app_mobile.operations SET state='committed',receipt=$2::jsonb WHERE id=$1::uuid",[op.id,db.json(receipt)]);
    });
    return receipt;
  }
  async function abort(user,id) {
    const op=await ownedOperation(user,id);
    check(op.kind==='project'&&op.state!=='committed'&&!op.payload.existing,'Esta operación no se puede cancelar como una importación nueva.',409);
    for(const state of Object.values(op.uploads)) {
      const fileId=state.file?.id||state.target_id;
      if(!fileId)continue;
      let file;
      try {file=await metadata(user,fileId);}catch(error){if(error.status===404)continue;throw error;}
      check(file.appProperties?.mobileOperation===op.id,'El archivo no pertenece a esta operación.',403);
      const result=await drive(user,'/files/'+fileId,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({trashed:true})});
      check(result.ok,'No se pudo cancelar la importación incompleta.',503);
    }
    await q("UPDATE app_mobile.operations SET state='conflict',receipt=$2::jsonb WHERE id=$1::uuid",[op.id,db.json({aborted:true})]);
    return {aborted:true};
  }
  function mediaUrl(id){return 'https://www.googleapis.com/drive/v3/files/'+id+'?alt=media';}
  async function pairRevision(key,source,workbook){
    check(/^[a-f0-9]{32}$/.test(source.md5Checksum||'')&&/^[a-f0-9]{32}$/.test(workbook.md5Checksum||''),'No se pudo comprobar el contenido de los archivos originales.',503);
    return digest(JSON.stringify([key,source.id,source.md5Checksum,workbook.id,workbook.md5Checksum]));
  }
  return {begin,upload,uploadStatus,commit,remove,abort,metadata,pairRevision};
}
