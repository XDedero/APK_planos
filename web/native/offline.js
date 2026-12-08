(() => {
  const state=async()=>{
    const response=await fetch('/api/native/state/');
    return response.json();
  };
  window.relOffline={
    nativeFetch:window.fetch.bind(window),
    // The local engine remains reachable when the Internet connection is lost.
    get offline(){return false;},get unavailable(){return false;},get syncing(){return busy;},
    state,
    sectorRequest:(_context,_body,send)=>send(),
    workbookRequest:(_metadata,_body,send)=>send(),
    draftsFor:async()=>null,
    publishedDraft:async()=>{},
    planSource:async plan=>{
      const url=plan.source_url||plan.svg_url;
      if(!url)return null;
      const response=await fetch(url);return response.ok?response.blob():null;
    },
    keepPlan:async()=>{},
    downloadedPlans:async()=>{const r=await fetch('/api/native/copies/');return (await r.json()).plans;},
    clearDownloadedPlan:async copy=>{const r=await fetch(copy.clear_url,{method:'POST'});if(!r.ok)throw new Error((await r.json()).error);},
    sync:async()=>{busy=true;try{return await window.planosNative.bridge('sync');}finally{busy=false;refresh();}},
    exportDrafts:async()=>JSON.stringify(await state(),null,2),
    discard:async()=>{throw new Error('Los documentos locales se conservan. Retira una copia desde el listado de planos.');},
    canLogout:async()=>{const s=await state();if(s.count){window.relPWA.open();window.relPWA.message('Hay cambios pendientes. Sincroniza antes de cerrar sesión.');return false;}return true;},
  };
  let busy=false;
  const dialog=document.createElement('dialog');dialog.className='pwa-panel';
  dialog.innerHTML='<header><h2>Este dispositivo</h2><button type="button" class="pwa-close" aria-label="Cerrar">×</button></header><p id="nativeConnection"></p><p id="nativePending"></p><button type="button" id="nativeSync" class="btn btn-primary">Sincronizar</button><p id="nativeMessage" role="status"></p>';
  dialog.style.cssText='border:1px solid #dbe5f3;border-radius:16px;padding:24px;max-width:min(420px,92vw);color:inherit;font:inherit';
  document.body.append(dialog);
  const message=text=>{dialog.querySelector('#nativeMessage').textContent=text;};
  window.relPWA={open:()=>{dialog.showModal();refresh();},message};
  dialog.querySelector('.pwa-close').onclick=()=>dialog.close();
  dialog.querySelector('#nativeSync').onclick=()=>window.relOffline.sync().then(s=>message(s.message||'Revisión terminada.')).catch(e=>message(e.message));
  async function refresh(){
    try {
      const s=await state();
      dialog.querySelector('#nativeConnection').textContent=navigator.onLine?'Documentos guardados en este dispositivo.':'Sin conexión. Puedes trabajar sobre tus copias locales.';
      dialog.querySelector('#nativePending').textContent=s.count?`${s.count} cambios pendientes de confirmar en la nube.`:'No hay cambios pendientes de sincronizar.';
      dialog.querySelector('#nativeSync').disabled=busy||!navigator.onLine;
    } catch(_){}
  }
  window.addEventListener('rel-offline-change',()=>{if(dialog.open)refresh();});
  window.addEventListener('online',()=>window.relOffline.sync().catch(()=>{}));
})();
