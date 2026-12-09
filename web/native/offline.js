(() => {
  async function state() {
    const response = await fetch('/api/native/state/');
    if (!response.ok) throw new Error('No se pudo consultar el trabajo de este dispositivo.');
    return response.json();
  }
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
  let busy = false, timer, stateLabel, checkFlight, installing = false;
  const dialog = document.createElement('dialog');
  dialog.className = 'pwa-panel';
  dialog.innerHTML = `
    <header class="d-flex justify-content-between align-items-center gap-2">
      <h2 class="h5 mb-0">Trabajo sin conexión</h2>
      <button type="button" class="btn-close pwa-close" aria-label="Cerrar"></button>
    </header>
    <p id="nativeConnection" class="mt-3"></p>
    <ul id="nativeProjects" class="list-unstyled"></ul>
    <p id="nativePending"></p>
    <div class="d-flex flex-wrap gap-2">
      <button type="button" id="nativeSync" class="btn btn-primary">Sincronizar pendientes</button>
      <button type="button" id="nativeUpdate" class="btn btn-outline-primary">Buscar actualización</button>
      <button type="button" class="btn btn-primary d-none" id="nativeUpdateInstall">Actualizar</button>
    </div>
    <p id="nativeMessage" class="mt-2 mb-0" role="status"></p>`;
  dialog.style.cssText = 'border:1px solid #dbe5f3;border-radius:16px;padding:20px;max-width:min(500px,92vw);max-height:86vh;overflow:auto;color:inherit;font:inherit';
  document.body.append(dialog);
  const $ = id => dialog.querySelector('#' + id);
  const message = text => { $('nativeMessage').textContent = text; };

  function open() {
    if (dialog.open) return;
    clearInterval(timer);
    dialog.showModal();
    refresh();
    timer = setInterval(refresh, 3000);
  }

  function action(text, callback) {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn btn-sm btn-outline-secondary';
    button.textContent = text;
    button.onclick = async () => {
      button.disabled = true;
      try { await callback(); }
      catch (error) { message(error.message); }
      finally { button.disabled = false; }
    };
    return button;
  }

  function projectItem(project, label) {
    const item = document.createElement('li');
    item.className = 'border-bottom py-2 text-break';
    const title = document.createElement('strong');
    title.textContent = project.name;
    const status = document.createElement('p');
    status.className = 'small mb-1';
    status.textContent = label;
    const controls = document.createElement('div');
    controls.className = 'd-flex flex-wrap gap-2';
    const kind = project.plan_kind || project.kind;
    controls.append(action(project.discard_url ? 'Abrir borrador' : 'Abrir plano', async () => {
      dialog.close();
      try {
        const opened = await window.projectWorkspace.openDeviceDraft(kind, project.detail_url);
        if (opened === false) open();
      } catch (error) { open(); throw error; }
    }));
    if (project.export_url) {
      const exportLink = document.createElement('a');
      exportLink.className = 'btn btn-sm btn-outline-secondary';
      exportLink.href = project.export_url;
      exportLink.download = project.name.replace(/\.[^.]+$/, '') + '.planproj';
      exportLink.textContent = 'Exportar proyecto';
      controls.append(exportLink);
    }
    if (project.discard_url) {
      controls.append(action('Descartar', async () => {
        dialog.close();
        const confirmed = await window.confirmAppAction('Descartar borrador',
          `¿Descartar el plano «${project.name}» de este dispositivo?`, 'Descartar borrador', { danger: true });
        open();
        if (!confirmed) return;
        const response = await fetch(project.discard_url, { method: 'POST' });
        if (!response.ok) throw new Error('El borrador cambió. Vuelve a abrir Trabajo sin conexión.');
        const {plan_id} = await response.json();
        (kind === 'pdf' ? window.pdfWorkflow : window.planWorkflow)?.removeDeleted(plan_id);
        message('Borrador descartado.');
        await refresh();
      }));
    }
    item.append(title, status, controls);
    return item;
  }

  async function refresh() {
    if (!dialog.open) return;
    try {
      const view = await state();
      if (!dialog.open) return;
      const projects = new Map();
      for (const row of view.rows) {
        if (row.kind === 'project' && row.detail_url) projects.set(row.entity, row);
      }
      const signature = JSON.stringify([view.drafts, [...projects.values()]]);
      if (signature !== stateLabel && window.projectWorkspace) {
        stateLabel = signature;
        const drafts = view.drafts.map(row => projectItem(row, 'Borrador guardado en este dispositivo'));
        const pending = [...projects.values()].map(row => projectItem(row, row.state === 'conflict' ?
          row.error || 'La publicación requiere revisión' :
          row.state === 'uploading' ? 'Publicación en curso' : 'Pendiente de publicar'));
        $('nativeProjects').replaceChildren(...drafts, ...pending);
      }
      $('nativeConnection').textContent = navigator.onLine ?
        'Los planos nuevos y sus cambios se conservan en este dispositivo.' :
        'Sin conexión. Puedes seguir trabajando sobre tus planos locales.';
      $('nativePending').textContent = view.count ?
        `${view.count} cambios pendientes de confirmar en la nube.` : 'No hay cambios pendientes de sincronizar.';
      $('nativeSync').disabled = busy || view.syncing || !navigator.onLine || !view.rows.some(row => row.state === 'pending');
    } catch (error) { message(error.message); }
  }

  const updateBanners = ['#viewLogin', '#viewMainMenu > .p-3'].flatMap(selector => {
    const section = document.querySelector(selector);
    if (!section) return [];
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn btn-primary w-100 mb-3 d-none';
    button.onclick = () => checkUpdate();
    section.prepend(button);
    return [button];
  });

  async function checkRelease(report = false, force = false) {
    if (!checkFlight) {
      checkFlight = window.planosNative.bridge('check-update', {force})
        .finally(() => { checkFlight = null; });
    }
    if (report) {
      $('nativeUpdate').disabled = true;
      message('Buscando actualizaciones de Android…');
    }
    try {
      const update = await checkFlight;
      $('nativeUpdateInstall').classList.toggle('d-none', !update.available);
      for (const button of updateBanners) {
        button.classList.toggle('d-none', !update.available);
        if (update.available) button.textContent = `Actualizar a Planos Local ${update.version}`;
      }
      if (report) message(update.available ? `Planos Local ${update.version} está disponible.` :
        `No hay un APK más reciente publicado. Versión instalada ${update.version}.`);
    } catch (error) {
      if (report) message(error.message);
    }
    finally {
      if (report) $('nativeUpdate').disabled = false;
    }
  }

  function checkUpdate(force = false) {
    open();
    return checkRelease(true, force);
  }

  async function installUpdate() {
    if (installing) return;
    const workspace = window.projectWorkspace?.active;
    if (window.workbookEditor?.hasUnsavedChanges || window.planSectors?.editing ||
        workspace?.plan._projectDirty || workspace?.isBusy?.()) {
      message('Guarda el plano y termina la edición antes de actualizar.');
      return;
    }
    installing = true;
    $('nativeUpdateInstall').disabled = true;
    message('Descargando la actualización. Mantén la app abierta.');
    try {
      const result = await window.planosNative.bridge('install-update');
      message(result.permissionNeeded ? 'Permite instalar desde Planos Local y vuelve a la app.' :
        'Confirma la actualización en el instalador de Android.');
    } catch (error) { message(error.message); }
    finally {
      installing = false;
      $('nativeUpdateInstall').disabled = false;
    }
  }

  window.relPWA = {open, message, checkUpdate};
  dialog.querySelector('.pwa-close').onclick = () => dialog.close();
  dialog.addEventListener('close', () => { if (!dialog.open) clearInterval(timer); });
  $('nativeSync').onclick = () => window.relOffline.sync().then(result => message(result.message)).catch(error => message(error.message));
  $('nativeUpdate').onclick = () => checkUpdate(true);
  $('nativeUpdateInstall').onclick = installUpdate;
  const menu = document.getElementById('nativeDeviceMenu');
  if (menu) {
    menu.hidden = false;
    menu.querySelector('button').onclick = open;
  }
  window.addEventListener('load', () => {
    const url = new URL(location.href);
    if (url.searchParams.get('actualizar') === '1') {
      url.searchParams.delete('actualizar');
      history.replaceState(null, '', url);
      checkUpdate();
    } else if (updateBanners.length) checkRelease();
  }, {once: true});
  window.addEventListener('planos-update-resume', () => { if (updateBanners.length) checkRelease(); });
  if (updateBanners.length) setInterval(() => { if (!document.hidden) checkRelease(); }, 5 * 60 * 1000);
  window.addEventListener('rel-offline-change', refresh);
  window.addEventListener('offline', refresh);
  window.addEventListener('online', () => window.relOffline.sync().catch(() => {}));
})();
