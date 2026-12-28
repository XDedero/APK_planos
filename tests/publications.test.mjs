import test from 'node:test';
import assert from 'node:assert/strict';
import {webcrypto,createHash} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {createPublications} from '../supabase-api/functions/mobile-api/publications.mjs';
globalThis.crypto??=webcrypto;
class PublicError extends Error{constructor(message,status=400){super(message);this.status=status;}}
const id='83d6342c-c1e3-48a5-861c-df5fe9efbd27';
const user={company_id:'company-a',principal_id:'principal-a',username:'owner',role:'administrator'};
const value={protocol:2,operation_id:id,project_key:'project_test',base_revision:'',kind:'pdf',name:'Test',pages:[{width:600,height:800}],
 manifest:{format:'motor-plan-project',version:3,kind:'pdf',name:'Test',owner_username:'owner',workbook_mode:'template',sectors:[],
  sheets:[{name:'Motor',is_listing:false,is_primary:false,listing_order:0}],markers:[]},
 files:{source:{size:4,md5:'a'.repeat(32),sha256:'b'.repeat(64)},workbook:{size:4,md5:'c'.repeat(32),sha256:'d'.repeat(64)}}};
function fixture(overrides={}) {
 const rows=[];const changes=[];
 const base={PublicError,requireValue:(v,m,s)=>{if(!v)throw new PublicError(m,s);},
 digest:async s=>createHash('sha256').update(s).digest('hex'),table:(s,t)=>`"${s}"."${t}"`,mirror:()=> 'tenant_a',canEdit:async()=>true,
 projects:async()=>[],project:async()=>null,credentials:async()=>({folders:{pdf:'pdf',excel:'excel'}}),
 q:async(sql,args)=>{
  if(sql.startsWith('INSERT INTO app_mobile.operations')){rows.push({id:args[0],company_id:args[1],principal_id:args[2],entity:args[3],kind:args[4],payload:structuredClone(args[6]),uploads:{},state:'reserved'});return [];}
  if(sql.startsWith('SELECT * FROM app_mobile.operations'))return rows.filter(r=>r.id===args[0]&&(!sql.includes('company_id=$2')||(r.company_id===args[1]&&r.principal_id===args[2])));
  return [];
 },db:{json:value=>value,begin:async()=>{throw new Error('simulated database failure');}},
 drive:async(_u,path,opts)=>{changes.push([path,opts]);return new Response('{}',{status:200});}};
 return {api:createPublications({...base,...overrides}),rows,changes};
}
test('viewers cannot reserve an upload',async()=>{
 const {api}=fixture();await assert.rejects(api.begin({...user,role:'viewer'},value),e=>e.status===403);
});
test('another company cannot reuse an operation',async()=>{
 const {api}=fixture();await api.begin(user,value);
 await assert.rejects(api.begin({...user,company_id:'company-b'},value),e=>e.status===404);
});
test('a changed cloud revision is rejected before upload',async()=>{
 const {api}=fixture({projects:async()=>[{id:'pdf',projectKey:value.project_key}],project:async()=>({id:'pdf',revision:'new',legacy_revision:'legacy',sourceMetadata:{md5Checksum:'a'.repeat(32)}})});
 await assert.rejects(api.begin(user,{...value,base_revision:'stale'}),e=>e.status===409);
});
test('an existing project reuses its PDF even with no recorded upload state',async()=>{
 const sourceMetadata={id:'pdf',size:'4',md5Checksum:value.files.source.md5,appProperties:{associationKey:value.project_key}};
 const existing={id:'pdf',source:'pdf',workbook:'book',revision:'v1',owner_username:'owner',sourceMetadata};
 const {api,rows,changes}=fixture({projects:async()=>[{id:'pdf',projectKey:value.project_key}],project:async()=>existing});
 const edit={...value,base_revision:'v1'};
 await assert.rejects(api.begin(user,{...edit,files:{...edit.files,source:{...value.files.source,size:5}}}),e=>e.status===409);
 await api.begin(user,edit);
 await api.begin(user,edit);
 assert.deepEqual(rows[0].uploads,{});
 assert.deepEqual(await api.uploadStatus(user,id,'source'),{offset:4});
 assert.deepEqual(await api.upload(user,id,'source',{}),{offset:4});
 assert.deepEqual(await api.uploadStatus(user,id,'workbook'),{offset:0});
 assert.deepEqual(changes,[]);
});
test('a publication keeps its authorized sector across reservation and upload',async()=>{
 const sector='b15c9695-f324-4501-9278-c750152184fc';
 const existing={id:'pdf',revision:'v1',owner_username:'owner',sourceMetadata:{size:'4',md5Checksum:value.files.source.md5}};
 let allowed=sector;
 const {api,changes}=fixture({projects:async()=>[{id:'pdf',projectKey:value.project_key}],project:async()=>existing,
  canEdit:async(_user,_key,_owner,sectorId)=>sectorId===allowed});
 const edit={...value,base_revision:'v1',manifest:{...value.manifest,sectors:[{id:sector}]}};
 await assert.rejects(api.begin(user,edit),e=>e.status===403);
 await assert.rejects(api.begin(user,{...edit,edit_sector_id:id}),e=>e.status===403);
 await api.begin(user,{...edit,edit_sector_id:sector});
 allowed=id;
 await assert.rejects(api.upload(user,id,'workbook',new Request('https://test.invalid')),e=>e.status===403);
 await assert.rejects(api.commit(user,{operation_id:id}),e=>e.status===403);
 assert.deepEqual(changes,[]);
});
test('delete permanently removes Drive files and fails if Drive refuses',async()=>{
 const item={id:'pdf',projectKey:'project_test',source:'pdf',workbook:'book',revision:'v1',owner_username:'owner'};
 const {api,changes}=fixture({
  project:async()=>item,
  drive:async(_u,path,opts)=>{changes.push([path,opts]);if(opts?.method==='DELETE')return new Response('{}',{status:503});return JSON.stringify?new Response(JSON.stringify({id:path.split('/')[2],appProperties:{associationKey:'project_test'}}),{status:200}):new Response('{}',{status:200});},
 });
 await assert.rejects(api.remove({...user,primary_administrator:true},'pdf',{operation_id:id,base_revision:'v1'}),e=>e.status===503);
 assert.deepEqual(changes.filter(([,opts])=>opts?.method==='DELETE').map(([p])=>p),['/files/pdf']);
});
test('non-primary administrator and unassigned workers without can_delete_plans cannot delete',async()=>{
 const {api,changes}=fixture({project:async()=>({id:'pdf',projectKey:'project_test',source:'pdf',workbook:'book',revision:'v1',owner_username:'owner'})});
 await assert.rejects(api.remove({...user,role:'worker'},'pdf',{operation_id:id}),e=>e.status===403);
 await assert.rejects(api.remove({...user,role:'administrator',primary_administrator:false,can_delete_plans:false},'pdf',{operation_id:id}),e=>e.status===403);
 assert.equal(changes.length,0);
});
test('delegated user with can_delete_plans can permanently delete project',async()=>{
 const executed=[];
 const item={id:'pdf_del_ok',projectKey:'project_del_ok',name:'Plano D',source:'pdf_del_ok',workbook:'wb_del_ok',revision:'v1',owner_username:'owner'};
 const tx={unsafe:async(sql,args=[])=>{executed.push({sql,args});return [];}};
 const {api,changes}=fixture({
  tenant:()=>'tenant_a',
  project:async()=>item,
  db:{json:v=>v,begin:async cb=>cb(tx)},
  drive:async(_u,path,opts)=>{changes.push([path,opts]);if(opts?.method==='DELETE'&&path==='/files/wb_del_ok')return new Response('{}',{status:404});return new Response('{}',{status:200});},
 });
 const receipt=await api.remove({...user,role:'worker',primary_administrator:false,can_delete_plans:true},'pdf_del_ok',{operation_id:id,base_revision:'v1'});
 assert.deepEqual(receipt,{deleted:true,projectKey:'project_del_ok',cloud_key:'project_del_ok',cloud_origin:'pdf_del_ok'});
 assert.deepEqual(changes.filter(([,opts])=>opts?.method==='DELETE').map(([p])=>p),['/files/pdf_del_ok','/files/wb_del_ok']);
});
test('Drive metadata-only revisions do not invalidate identical project content',async()=>{
 const {api}=fixture();const source={id:'pdf',version:'1',md5Checksum:'a'.repeat(32)},book={id:'book',version:'1',md5Checksum:'b'.repeat(32)};
 const first=await api.pairRevision('project_test',source,book);
 assert.equal(await api.pairRevision('project_test',{...source,version:'9'},{...book,version:'8'}),first);
 assert.notEqual(await api.pairRevision('project_test',source,{...book,md5Checksum:'c'.repeat(32)}),first);
});

test('delete permanently removes project and tombstones without inserting into mobileApp_deletedplanrecord',async()=>{
 const executed=[];
 const mk='11111111-1111-4111-8111-111111111111';
 const item={id:'pdf_del_1',projectKey:'project_del_1',name:'Plano A',source:'pdf_del_1',workbook:'wb_del_1',revision:'v1',owner_username:'owner'};
 const tx={unsafe:async(sql,args=[])=>{
  executed.push({sql,args});
  if(sql.includes('information_schema.tables')||sql.includes('information_schema.columns'))return [{ok:1}];
  if(sql.startsWith('SELECT id FROM "tenant_a"."mobileApp_pdfplan"')&&sql.includes('cloud_key='))return [{id:318}];
  if(sql.startsWith('SELECT id FROM "tenant_a"."mobileApp_pdfplan"')&&sql.includes('draft_of_id'))return [{id:318},{id:319}];
  if(sql.includes('SELECT DISTINCT maintenance_key::text AS mk'))return [{mk}];
  if(sql.includes('SELECT DISTINCT name FROM "tenant_a"."mobileApp_pdfplan"')&&sql.includes('id = ANY'))return [{name:'Plano A'}];
  if(sql.includes('SELECT id::text AS id, maintenance_key::text AS maintenance_key, assignee_id'))return [{id:'22222222-2222-4222-8222-222222222222',maintenance_key:mk,assignee_id:2,assigned_by_id:1}];
  if(sql.includes('FROM "tenant_a"."mobileApp_maintenancesubmission"'))return [{id:77,maintenance_key:mk,status:'pending',submitted_by_id:2,button_name:'B1',drive_images:[]}];
  if(sql.includes('DELETE FROM "tenant_a"."mobileApp_maintenancenotification"'))return [{recipient_id:2}];
  return [];
 }};
 const {api,changes}=fixture({
  tenant:()=>'tenant_a',
  project:async()=>item,
  db:{json:v=>v,begin:async cb=>cb(tx)},
 });
 const receipt=await api.remove({...user,primary_administrator:true},'pdf_del_1',{operation_id:id,base_revision:'v1'});
 assert.deepEqual(receipt,{deleted:true,projectKey:'project_del_1',cloud_key:'project_del_1',cloud_origin:'pdf_del_1'});
 assert.deepEqual(changes.filter(([,opts])=>opts?.method==='DELETE').map(([p])=>p),['/files/pdf_del_1','/files/wb_del_1']);
 const idx=pred=>executed.findIndex(e=>pred(e.sql));
 const tombInsert=idx(s=>s.includes('INSERT INTO "tenant_a"."mobileApp_deletedplanrecord"'));
 assert.equal(tombInsert,-1);
 const iMarker=idx(s=>s.includes('DELETE FROM "tenant_a"."mobileApp_pdfmarker"'));
 const iReceipt=idx(s=>s.includes('DELETE FROM "tenant_a"."mobileApp_projectsyncreceipt"'));
 const iSaved=idx(s=>s.includes('DELETE FROM "tenant_a"."mobileApp_savedproject"'));
 const iLive=idx(s=>s.includes('DELETE FROM "tenant_a"."mobileApp_liveplanstate"'));
 const iRole=idx(s=>s.includes('DELETE FROM "tenant_a"."mobileApp_planrole_pdf_plans"'));
 const iDraft=idx(s=>s.includes('DELETE FROM "tenant_a"."mobileApp_pdfplan"')&&s.includes('draft_of_id IS NOT NULL'));
 const iParent=idx(s=>s.includes('DELETE FROM "tenant_a"."mobileApp_pdfplan"')&&!s.includes('draft_of_id IS NOT NULL'));
 const iNotifMk=idx(s=>s.includes('DELETE FROM "tenant_a"."mobileApp_maintenancenotification"')&&s.includes('maintenance_key'));
 const iNotifRep=idx(s=>s.includes('DELETE FROM "tenant_a"."mobileApp_maintenancenotification"')&&s.includes('repair_id'));
 const iNotifPlan=idx(s=>s.includes('DELETE FROM "tenant_a"."mobileApp_maintenancenotification"')&&s.includes("kind <> 'low_stock'"));
 const iEvidDetach=idx(s=>s.includes('UPDATE "tenant_a"."mobileApp_repairevidence"')&&s.includes('SET repair_id=NULL'));
 const iPartDel=idx(s=>s.includes('DELETE FROM "tenant_a"."mobileApp_maintenancepartusage"')&&s.includes('repair_id IN'));
 const iResolvedDel=idx(s=>s.includes('DELETE FROM "tenant_a"."mobileApp_resolveddefect"'));
 const iRepair=idx(s=>s.includes('DELETE FROM "tenant_a"."mobileApp_defectrepair"'));
 const iSubDel=idx(s=>s.includes('DELETE FROM "tenant_a"."mobileApp_maintenancesubmission"'));
 const iLatest=idx(s=>s.includes('DELETE FROM "tenant_a"."mobileApp_latestmaintenance"'));
 const iInboxTouch=idx(s=>s.includes('INSERT INTO "tenant_a"."mobileApp_maintenanceinboxstate"'));
 const iGrant=idx(s=>s.includes('DELETE FROM "tenant_a"."mobileApp_planeditgrant"'));
 const iTomb=idx(s=>s.includes('DELETE FROM "tenant_a"."mobileApp_deletedplanrecord"'));
 const iMobile=idx(s=>s.includes('DELETE FROM app_mobile.projects'));
 for(const i of [iMarker,iReceipt,iSaved,iLive,iRole,iDraft,iParent,iNotifMk,iNotifRep,iNotifPlan,iEvidDetach,iPartDel,iResolvedDel,iRepair,iSubDel,iLatest,iInboxTouch,iGrant,iTomb,iMobile]){
  assert.ok(i>=0,`Expected SQL step to execute (got ${i})`);
 }
 assert.ok(iMarker<iParent&&iReceipt<iParent&&iSaved<iParent&&iLive<iParent&&iRole<iParent&&iDraft<iParent,'Child rows and drafts must be deleted before mobileApp_pdfplan');
 assert.ok(iNotifMk<iRepair&&iNotifRep<iRepair&&iEvidDetach<iRepair&&iPartDel<iRepair&&iResolvedDel<iRepair,'Notifications, evidence, part usages, and resolved defects must be cleaned before defectrepair');
 assert.equal(executed[iParent].sql.includes("COALESCE(source,'')=''"),false,'Full PWA plans must be deleted along with APK stubs');
 assert.deepEqual(executed[iParent].args,[[318,319]]);
});

test('delete with empty source guards against blank cloud_origin match',async()=>{
 const executed=[];
 const item={id:'pdf_del_empty',projectKey:'project_del_empty',name:'Plano Vacio',source:'',workbook:'',revision:'v1',owner_username:'owner'};
 const tx={unsafe:async(sql,args=[])=>{
  executed.push({sql,args});
  if(sql.includes('information_schema.tables'))return [{ok:1}];
  return [];
 }};
 const {api}=fixture({
  tenant:()=>'tenant_a',
  project:async()=>item,
  db:{json:v=>v,begin:async cb=>cb(tx)},
 });
 await api.remove({...user,primary_administrator:true},'pdf_del_empty',{operation_id:id,base_revision:'v1'});
 const matchSql=executed.find(e=>e.sql.startsWith('SELECT id FROM "tenant_a"."mobileApp_pdfplan"'));
 assert.ok(matchSql);
 assert.ok(matchSql.sql.includes("$2 <> '' AND cloud_origin=$2"));
 const mirrorSaved=executed.find(e=>e.sql.includes('DELETE FROM "tenant_a"."saved_projects"'));
 assert.ok(mirrorSaved&&mirrorSaved.sql.includes("$1 <> '' AND pdf_drive_file_id=$1"));
});

test('index.ts registration approval checks can_delete_plans column before inserting into mobileApp_companyaccount',()=>{
 const source=readFileSync(new URL('../supabase-api/functions/mobile-api/index.ts',import.meta.url),'utf8');
 const reqBlock=source.slice(source.indexOf("if(action==='requests')"),source.indexOf("if(action==='requests')")+1500);
 assert.ok(reqBlock.includes("column_name='can_delete_plans'"));
 assert.ok(reqBlock.includes('can_delete_plans) VALUES($1::uuid,$2,$3,$4,$5,$6,false)'));
});

test('index.ts category delete detaches child category_id references before removing buttoncategory and handles 23505',()=>{
 const source=readFileSync(new URL('../supabase-api/functions/mobile-api/index.ts',import.meta.url),'utf8');
 const catStart=source.indexOf("if(action==='categories')");
 const catEnd=source.indexOf("if(action==='requests')",catStart);
 const catBlock=source.slice(catStart,catEnd);
 assert.ok(catBlock.includes("mobileApp_pdfmarker"));
 assert.ok(catBlock.includes("mobileApp_savedmotor"));
 assert.ok(catBlock.includes("mobileApp_sparepart"));
 assert.ok(catBlock.includes("SET category_id=NULL"));
 assert.ok(catBlock.includes("error?.code==='23505'"));
 assert.ok(catBlock.includes("uuidPattern.test"));
});

test('commit() verifies metadata and patches appProperties concurrently for source and workbook',async()=>{
 const md5Src='a'.repeat(32);
 const md5Wb='c'.repeat(32);
 const opRow={
  id,company_id:user.company_id,principal_id:user.principal_id,entity:value.project_key,kind:'project',state:'uploaded',
  payload:{...value,owner_username:'owner',existing:null},
  uploads:{
   source:{file:{id:'src_file_1',size:'4',md5Checksum:md5Src,appProperties:{}}},
   workbook:{file:{id:'wb_file_1',size:'4',md5Checksum:md5Wb,appProperties:{}}},
  },
 };
 const activeGet=new Set();
 const activePatch=new Set();
 let maxGetConcurrency=0;
 let maxPatchConcurrency=0;
 const tx={unsafe:async(sql)=>{
  if(sql.includes('SELECT p.drive_file_id,w.drive_file_id AS workbook'))return [{drive_file_id:'src_1',workbook:'wb_1'}];
  if(sql.includes('INSERT INTO "tenant_a"."workbook_documents"'))return [{id:11}];
  if(sql.includes('INSERT INTO "tenant_a"."pdf_plans"'))return [{id:22}];
  return [];
 }};
 const delay=ms=>new Promise(resolve=>setTimeout(resolve,ms));
 const {api}=fixture({
  tenant:()=>'tenant_a',
  q:async(sql,args)=>{
   if(sql.startsWith('SELECT * FROM app_mobile.operations'))return args[0]===id?[opRow]:[];
   return [];
  },
  db:{json:v=>v,begin:async cb=>cb(tx)},
  drive:async(_u,path,opts)=>{
   const isPatch=opts?.method==='PATCH';
   const fileId=path.includes('src_file_1')?'src_file_1':'wb_file_1';
   const expectedMd5=fileId==='src_file_1'?md5Src:md5Wb;
   if(isPatch){
    activePatch.add(fileId);
    maxPatchConcurrency=Math.max(maxPatchConcurrency,activePatch.size);
    await delay(40);
    activePatch.delete(fileId);
    return new Response(JSON.stringify({id:fileId,size:'4',md5Checksum:expectedMd5,trashed:false,appProperties:{associationKey:value.project_key}}),{status:200});
   }
   activeGet.add(fileId);
   maxGetConcurrency=Math.max(maxGetConcurrency,activeGet.size);
   await delay(40);
   activeGet.delete(fileId);
   return new Response(JSON.stringify({id:fileId,size:'4',md5Checksum:expectedMd5,trashed:false,appProperties:{}}),{status:200});
  },
 });
 const receipt=await api.commit(user,{operation_id:id});
 assert.equal(receipt.source,'src_file_1');
 assert.equal(receipt.workbook,'wb_file_1');
 assert.equal(maxGetConcurrency,2,'Expected source and workbook metadata checks to run concurrently');
 assert.equal(maxPatchConcurrency,2,'Expected source and workbook appProperties PATCH calls to run concurrently');
});

test('begin() uses findProject without scanning projects() and upload() passes versionOnly',async()=>{
 let projectsCalls=0;
 let findCalls=[];
 let projectOpts=[];
 const sourceMetadata={id:'pdf',size:'4',md5Checksum:value.files.source.md5,appProperties:{associationKey:value.project_key}};
 const existing={id:'pdf',source:'pdf',workbook:'book',revision:'v1',owner_username:'owner',sourceMetadata};
 const {api}=fixture({
  projects:async()=>{projectsCalls++;return[];},
  findProject:async(_u,key)=>{findCalls.push(key);return existing;},
  project:async(_u,_id,opts)=>{projectOpts.push(opts);return existing;},
  drive:async(_u,path)=>{
   if(path.includes('/generateIds'))return new Response(JSON.stringify({ids:['wb_gen']}),{status:200});
   return new Response('{}',{status:200,headers:{location:'https://www.googleapis.com/upload/drive/v3/files/wb_gen?uploadType=resumable&upload_id=1'}});
  },
 });
 await api.begin(user,{...value,base_revision:'v1'});
 assert.equal(projectsCalls,0,'begin() should not call projects() when findProject is provided');
 assert.deepEqual(findCalls,[value.project_key]);
 const req=new Request('https://test.invalid',{method:'PUT',headers:{'Content-Range':'bytes 0-3/4'},body:new Uint8Array([1,2,3,4])});
 // First chunk should check revision with {versionOnly:true} and fail gracefully on mock upload response.
 await assert.rejects(()=>api.upload(user,id,'workbook',req),()=>true);
 assert.deepEqual(projectOpts,[{versionOnly:true}]);
});

test('commit() batches sheets, deduplicates categories, markers, and description refs',async()=>{
 const md5Src='a'.repeat(32);
 const md5Wb='c'.repeat(32);
 const cat1='44444444-4444-4444-8444-444444444444';
 const cat2='55555555-5555-4555-8555-555555555555';
 const richValue={
  ...value,
  manifest:{
   ...value.manifest,
   sheets:[
    {name:'Hoja 1',is_listing:false,is_primary:false,listing_order:0},
    {name:'Hoja 2',is_listing:false,is_primary:false,listing_order:1},
    {name:'Hoja 3',is_listing:false,is_primary:false,listing_order:2},
   ],
   markers:Array.from({length:10},(_,i)=>({
    page:1,x:0.1+i*0.05,y:0.2,label:'B'+i,sheet:'Hoja '+((i%3)+1),
    category_id:i%2===0?cat1:cat2,
    category_name:i%2===0?'Motores':'Bombas',
    descriptions:[{key:'k',value:'v'+i}],
   })),
  },
 };
 const opRow={
  id,company_id:user.company_id,principal_id:user.principal_id,entity:value.project_key,kind:'project',state:'uploaded',
  payload:{...richValue,owner_username:'owner',existing:null},
  uploads:{
   source:{file:{id:'src_batch',size:'4',md5Checksum:md5Src,appProperties:{associationKey:value.project_key}}},
   workbook:{file:{id:'wb_batch',size:'4',md5Checksum:md5Wb,appProperties:{associationKey:value.project_key}}},
  },
 };
 const executed=[];
 const tx={unsafe:async(sql,args=[])=>{
  executed.push({sql,args});
  if(sql.includes('INSERT INTO "tenant_a"."workbook_documents"'))return [{id:11}];
  if(sql.includes('INSERT INTO "tenant_a"."pdf_plans"'))return [{id:22}];
  if(sql.includes('SELECT id::text AS id, lower(name) AS lname FROM "tenant_a"."button_categories"')){
   return [{id:cat1,lname:'motores'},{id:cat2,lname:'bombas'}];
  }
  return [];
 }};
 const {api}=fixture({
  tenant:()=>'tenant_a',
  q:async(sql,args)=>{
   if(sql.startsWith('SELECT * FROM app_mobile.operations'))return args[0]===id?[opRow]:[];
   return [];
  },
  db:{json:v=>v,begin:async cb=>cb(tx)},
  drive:async(_u,path)=>{
   const isSrc=path.includes('src_batch');
   return new Response(JSON.stringify({
    id:isSrc?'src_batch':'wb_batch',size:'4',md5Checksum:isSrc?md5Src:md5Wb,trashed:false,
    appProperties:{associationKey:value.project_key},
   }),{status:200});
  },
 });
 await api.commit(user,{operation_id:id});
 const sheetInserts=executed.filter(e=>e.sql.startsWith('INSERT INTO "tenant_a"."plan_workbook_sheets"'));
 const catInserts=executed.filter(e=>e.sql.startsWith('INSERT INTO "tenant_a"."button_categories"'));
 const catSelects=executed.filter(e=>e.sql.includes('FROM "tenant_a"."button_categories"'));
 const markerInserts=executed.filter(e=>e.sql.startsWith('INSERT INTO "tenant_a"."pdf_markers"'));
 const descInserts=executed.filter(e=>e.sql.startsWith('INSERT INTO "tenant_a"."workbook_button_description_refs"'));
 assert.equal(sheetInserts.length,1);
 assert.equal(sheetInserts[0].args.length,3*7);
 assert.equal(catInserts.length,1);
 assert.equal(catInserts[0].args.length,2*2);
 assert.equal(catSelects.length,1);
 assert.equal(markerInserts.length,1);
 assert.equal(markerInserts[0].args.length,10*17);
 assert.equal(markerInserts[0].args[7],cat1);
 assert.equal(markerInserts[0].args[17+7],cat2);
 assert.equal(descInserts.length,1);
 assert.equal(descInserts[0].args.length,10*3);
});

test('begin() commits metadata_only in a single round-trip when workbook MD5 matches',async()=>{
 const md5Src='a'.repeat(32);
 const md5Wb='c'.repeat(32);
 const shaSrc='b'.repeat(64);
 const shaWb='d'.repeat(64);
 const sourceMetadata={id:'pdf_m',size:'4',md5Checksum:md5Src,sha256Checksum:shaSrc,version:'3',appProperties:{associationKey:value.project_key}};
 const workbookMetadata={id:'wb_m',name:'book.xlsx',size:'4',md5Checksum:md5Wb,sha256Checksum:shaWb,version:'7',modifiedTime:'2026-12-28T03:00:00Z',appProperties:{associationKey:value.project_key}};
 const existing={id:'pdf_m',source:'pdf_m',workbook:'wb_m',revision:'v1',metadata_revision:'meta_v1',owner_username:'owner',sourceMetadata,workbookMetadata};
 const executed=[];
 const tx={unsafe:async(sql,args=[])=>{
  executed.push({sql,args});
  if(sql.includes('LEFT JOIN "tenant_a"."workbook_documents"'))return [{drive_file_id:'pdf_m',workbook:'wb_m'}];
  if(sql.includes('INSERT INTO "tenant_a"."workbook_documents"'))return [{id:11}];
  if(sql.includes('INSERT INTO "tenant_a"."pdf_plans"'))return [{id:22}];
  return [];
 }};
 const {api,changes}=fixture({
  tenant:()=>'tenant_a',
  findProject:async()=>existing,
  computeMetadataRevision:async()=>'meta_v2',
  q:async(sql)=>{
   if(sql.includes('information_schema.tables'))return [{ok:1}];
   if(sql.includes('FROM "tenant_a"."mobileApp_pdfplan"'))return [{source:'plans/real.pdf',has_saved:true}];
   return [];
  },
  db:{json:v=>v,begin:async cb=>cb(tx)},
 });
 const res=await api.begin(user,{...value,base_revision:'v1',base_metadata_revision:'meta_v1',metadata_only:true});
 assert.equal(res.committed,true);
 assert.equal(res.receipt.source,'pdf_m');
 assert.equal(res.receipt.workbook,'wb_m');
 assert.equal(res.receipt.metadata_revision,'meta_v2');
 assert.equal(changes.length,0,'metadata_only must not call Drive');
 assert.ok(executed.some(e=>e.sql.includes("INSERT INTO app_mobile.operations")&&e.sql.includes("'committed'")));
});

test('begin() metadata_only rejects stale base_metadata_revision or changed remote workbook MD5',async()=>{
 const sourceMetadata={id:'pdf_m',size:'4',md5Checksum:'a'.repeat(32),appProperties:{associationKey:value.project_key}};
 const workbookMetadata={id:'wb_m',size:'4',md5Checksum:'c'.repeat(32),appProperties:{associationKey:value.project_key}};
 const existing={id:'pdf_m',source:'pdf_m',workbook:'wb_m',revision:'v1',metadata_revision:'meta_new',owner_username:'owner',sourceMetadata,workbookMetadata};
 const {api}=fixture({findProject:async()=>existing});
 await assert.rejects(
  api.begin(user,{...value,base_revision:'v1',base_metadata_revision:'meta_old',metadata_only:true}),
  e=>e.status===409,
 );
 const existingDiffWb={...existing,metadata_revision:'meta_v1',workbookMetadata:{...workbookMetadata,md5Checksum:'f'.repeat(32)}};
 const {api:api2}=fixture({findProject:async()=>existingDiffWb});
 await assert.rejects(
  api2.begin(user,{...value,base_revision:'v1',base_metadata_revision:'meta_v1',metadata_only:true}),
  e=>e.status===409,
 );
});

test('begin() metadata_only returns require_workbook for empty PWA stub without inserting operation',async()=>{
 const sourceMetadata={id:'pdf_stub',size:'4',md5Checksum:'a'.repeat(32),appProperties:{associationKey:value.project_key}};
 const workbookMetadata={id:'wb_stub',size:'4',md5Checksum:'c'.repeat(32),appProperties:{associationKey:value.project_key}};
 const existing={id:'pdf_stub',source:'pdf_stub',workbook:'wb_stub',revision:'v1',owner_username:'owner',sourceMetadata,workbookMetadata};
 const {api,rows}=fixture({
  tenant:()=>'tenant_a',
  findProject:async()=>existing,
  q:async(sql)=>{
   if(sql.includes('information_schema.tables'))return [{ok:1}];
   if(sql.includes('FROM "tenant_a"."mobileApp_pdfplan"'))return [{source:'',has_saved:false}];
   return [];
  },
 });
 const res=await api.begin(user,{...value,base_revision:'v1',metadata_only:true});
 assert.deepEqual(res,{require_workbook:true});
 assert.equal(rows.length,0);
});

test('upload() uses single-shot multipart for <=4MiB and resumable fallback for partial chunks',async()=>{
 const md5Wb=createHash('md5').update(new Uint8Array([1,2,3,4])).digest('hex');
 const shaWb=createHash('sha256').update(new Uint8Array([1,2,3,4])).digest('hex');
 const recentCreatedAt=new Date().toISOString();
 const opRow={
  id,company_id:user.company_id,principal_id:user.principal_id,entity:value.project_key,kind:'project',state:'reserved',
  created_at:recentCreatedAt,
  payload:{...value,files:{source:value.files.source,workbook:{size:4,md5:md5Wb,sha256:shaWb}},owner_username:'owner',existing:{id:'pdf',source:'pdf',workbook:'wb_1',revision:'v1'}},
  uploads:{},
 };
 let projectCalls=0;
 const {api,changes}=fixture({
  q:async(sql,args)=>{
   if(sql.startsWith('SELECT * FROM app_mobile.operations'))return args[0]===id?[opRow]:[];
   return [];
  },
  project:async()=>{projectCalls++;return opRow.payload.existing;},
  drive:async(_u,path,opts)=>{
   changes.push([path,opts]);
   return new Response(JSON.stringify({id:'wb_1',size:'4',md5Checksum:md5Wb,trashed:false,appProperties:{associationKey:value.project_key}}),{status:200});
  },
 });
 const res=await api.upload(user,id,'workbook',new Request('https://test.invalid',{method:'PUT',headers:{'Content-Range':'bytes 0-3/4'},body:new Uint8Array([1,2,3,4])}));
 assert.deepEqual(res,{offset:4});
 assert.equal(projectCalls,0,'Recent reserved operation should skip redundant project(versionOnly) check');
 assert.equal(changes.length,1);
 assert.ok(changes[0][0].includes('uploadType=multipart'));
 assert.equal(changes[0][1].method,'PATCH');
 const patchBody=await changes[0][1].body.text();
 assert.ok(patchBody.includes('"associationKey"'));

 // Brand-new file POST must NOT include associationKey until commit().
 const opNew={...opRow,payload:{...opRow.payload,existing:null},uploads:{}};
 const {api:apiNew,changes:newChanges}=fixture({
  q:async(sql,args)=>{
   if(sql.startsWith('SELECT * FROM app_mobile.operations'))return args[0]===id?[opNew]:[];
   return [];
  },
  drive:async(_u,path,opts)=>{
   newChanges.push([path,opts]);
   if(path.includes('/generateIds'))return new Response(JSON.stringify({ids:['wb_new_1']}),{status:200});
   return new Response(JSON.stringify({id:'wb_new_1',size:'4',md5Checksum:md5Wb,trashed:false,appProperties:{mobileOperation:id}}),{status:200});
  },
 });
 const newRes=await apiNew.upload(user,id,'workbook',new Request('https://test.invalid',{method:'PUT',headers:{'Content-Range':'bytes 0-3/4'},body:new Uint8Array([1,2,3,4])}));
 assert.deepEqual(newRes,{offset:4});
 const postCall=newChanges.find(([p])=>p.includes('uploadType=multipart'));
 assert.ok(postCall&&postCall[1].method==='POST');
 const postBody=await postCall[1].body.text();
 assert.equal(postBody.includes('associationKey'),false,'New file upload must omit associationKey until commit()');

 // Partial chunk (first 2 of 4 bytes) must use resumable upload.
 const opResumable={...opRow,uploads:{}};
 const {api:apiRes,changes:resChanges}=fixture({
  q:async(sql,args)=>{
   if(sql.startsWith('SELECT * FROM app_mobile.operations'))return args[0]===id?[opResumable]:[];
   return [];
  },
  drive:async(_u,path,opts)=>{
   resChanges.push([path,opts]);
   if(opts?.method==='PATCH'&&path.includes('uploadType=resumable'))return new Response('{}',{status:200,headers:{location:'https://www.googleapis.com/upload/drive/v3/files/wb_1?uploadType=resumable&upload_id=9'}});
   return new Response(null,{status:308,headers:{range:'bytes=0-1'}});
  },
 });
 const partialRes=await apiRes.upload(user,id,'workbook',new Request('https://test.invalid',{method:'PUT',headers:{'Content-Range':'bytes 0-1/4'},body:new Uint8Array([1,2])}));
 assert.deepEqual(partialRes,{offset:2});
 assert.ok(resChanges[0][0].includes('uploadType=resumable'));
});

test('delete without local mobileApp_pdfplan row still cascades by projectKey and planName while sparing low_stock and general notices',async()=>{
 const executed=[];
 const item={id:'pdf_orphan',projectKey:'project_orphan',name:'Plano Fantasma',source:'pdf_orphan',workbook:'wb_orphan',revision:'v1',owner_username:'owner'};
 const tx={unsafe:async(sql,args=[])=>{
  executed.push({sql,args});
  if(sql.includes('information_schema.tables')||sql.includes('information_schema.columns'))return [{ok:1}];
  if(sql.includes('SELECT id::text AS id, maintenance_key::text AS maintenance_key, assignee_id'))return [];
  if(sql.includes('FROM "tenant_a"."mobileApp_maintenancesubmission"'))return [{id:88,maintenance_key:'99999999-9999-4999-8999-999999999999',status:'uploading',submitted_by_id:3,button_name:'B1',drive_images:[]}];
  if(sql.includes('DELETE FROM "tenant_a"."mobileApp_maintenancenotification"'))return [{recipient_id:3}];
  return [];
 }};
 const restoreCalls=[];
 const {api}=fixture({
  tenant:()=>'tenant_a',
  project:async()=>item,
  spareParts:{restoreUsage:async(_u,_uid,opts)=>{restoreCalls.push(opts);},confirmUsage:async()=>{}},
  db:{json:v=>v,begin:async cb=>cb(tx)},
 });
 await api.remove({...user,primary_administrator:true},'pdf_orphan',{operation_id:id,base_revision:'v1'});
 assert.equal(restoreCalls.length,1);
 assert.equal(restoreCalls[0].submissionId,88);
 const planNotifDel=executed.find(e=>e.sql.includes('DELETE FROM "tenant_a"."mobileApp_maintenancenotification"')&&e.sql.includes("kind <> 'low_stock'"));
 assert.ok(planNotifDel);
 assert.deepEqual(planNotifDel.args,[['Plano Fantasma']]);
 assert.ok(executed.some(e=>e.sql.includes('DELETE FROM "tenant_a"."mobileApp_maintenancesubmission"')));
 assert.ok(executed.some(e=>e.sql.includes('INSERT INTO "tenant_a"."mobileApp_maintenanceinboxstate"')));
});

test('supersedes_operation_id keeps request_hash invariant and releases only the scoped lease',async()=>{
 const priorOpId='11111111-2222-4333-8444-555555555555';
 const updates=[];
 const {api,rows}=fixture({
  q:async(sql,args=[])=>{
   if(sql.startsWith("UPDATE app_mobile.operations SET state='conflict' WHERE id=$1::uuid")){
    updates.push({sql,args});
    return [];
   }
   if(sql.startsWith('INSERT INTO app_mobile.operations')){
    rows.push({id:args[0],company_id:args[1],principal_id:args[2],entity:args[3],kind:args[4],payload:structuredClone(args[6]),uploads:{},state:'reserved'});
    return [];
   }
   if(sql.startsWith('SELECT * FROM app_mobile.operations'))return rows.filter(r=>r.id===args[0]&&(!sql.includes('company_id=$2')||(r.company_id===args[1]&&r.principal_id===args[2])));
   return [];
  },
 });
 await api.begin(user,{...value,supersedes_operation_id:priorOpId});
 assert.equal(updates.length,1);
 assert.deepEqual(updates[0].args,[priorOpId,user.company_id,user.principal_id,value.project_key]);
 // Replaying without supersedes_operation_id must match the exact same request_hash!
 const replay=await api.begin(user,value);
 assert.deepEqual(replay,{operation_id:id,resumed:true});
 // Invalid supersedes_operation_id is rejected cleanly.
 await assert.rejects(api.begin(user,{...value,operation_id:'99999999-1111-4111-8111-111111111111',supersedes_operation_id:'bad-id'}),e=>e.status===400);
});

test('commit attaches live_revision and content_revision when liveState is provided',async()=>{
 const md5Src='a'.repeat(32);
 const md5Wb='c'.repeat(32);
 const opRow={
  id,company_id:user.company_id,principal_id:user.principal_id,entity:value.project_key,kind:'project',state:'uploaded',
  payload:{...value,owner_username:'owner',existing:{id:'src_1',source:'src_1',workbook:'wb_1',revision:'v1',sourceMetadata:{id:'src_1',size:'4',md5Checksum:md5Src,appProperties:{associationKey:value.project_key}},workbookMetadata:{id:'wb_1',size:'4',md5Checksum:md5Wb,appProperties:{associationKey:value.project_key}}}},
  uploads:{
   source:{file:{id:'src_1',size:'4',md5Checksum:md5Src,appProperties:{associationKey:value.project_key}}},
   workbook:{file:{id:'wb_1',size:'4',md5Checksum:md5Wb,appProperties:{associationKey:value.project_key}}},
  },
 };
 const tx={unsafe:async(sql)=>{
  if(sql.includes('SELECT p.drive_file_id,w.drive_file_id AS workbook'))return [{drive_file_id:'src_1',workbook:'wb_1'}];
  if(sql.includes('INSERT INTO "tenant_a"."workbook_documents"'))return [{id:11}];
  if(sql.includes('INSERT INTO "tenant_a"."pdf_plans"'))return [{id:22}];
  return [];
 }};
 const {api}=fixture({
  tenant:()=>'tenant_a',
  q:async(sql,args)=>{
   if(sql.startsWith('SELECT * FROM app_mobile.operations'))return args[0]===id?[opRow]:[];
   return [];
  },
  db:{json:v=>v,begin:async cb=>cb(tx)},
  liveState:async()=>({revision:'1:5:content-hash',content_revision:'content-hash'}),
 });
 const receipt=await api.commit(user,{operation_id:id});
 assert.equal(receipt.live_revision,'1:5:content-hash');
 assert.equal(receipt.content_revision,'content-hash');
});
