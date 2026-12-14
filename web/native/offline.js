(() => {
  async function state() {
    const response = await fetch('/api/native/state/');
    if (!response.ok) throw new Error('No se pudo consultar el trabajo de este dispositivo.');
    return response.json();
  }
  window.relOffline={
    nativeFetch:window.fetch.bind(window),
    // The local engine remains reachable when the Internet connection is lost.
    get offline(){return false;},get unavailable(){return false;},get syncing(){return busy;},get liveSending(){return false;},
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
    sync:async()=>{busy=true;try{return await window.planosNative.bridge('sync');}finally{busy=false;refresh();refreshMenuNotice();}},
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
      const isConflict = project.state === 'conflict';
      const titleLabel = isConflict ? 'Descartar cambios en conflicto' : 'Descartar borrador';
      const bodyLabel = isConflict
        ? `¿Descartar los cambios locales pendientes de «${project.name}» para recibir la versión de la nube? Puedes exportar una copia antes.`
        : `¿Descartar el plano «${project.name}» de este dispositivo?`;
      const actionLabel = isConflict ? 'Descartar cambios' : 'Descartar borrador';
      controls.append(action(isConflict ? 'Descartar cambios' : 'Descartar', async () => {
        dialog.close();
        const confirmed = await window.confirmAppAction(titleLabel, bodyLabel, actionLabel, { danger: true });
        open();
        if (!confirmed) return;
        const response = await fetch(project.discard_url, { method: 'POST' });
        if (!response.ok) throw new Error(isConflict ? 'No se pudo descartar el conflicto.' : 'El borrador cambió. Vuelve a abrir Trabajo sin conexión.');
        const data = await response.json();
        if (!isConflict && data.plan_id) (kind === 'pdf' ? window.pdfWorkflow : window.planWorkflow)?.removeDeleted(data.plan_id);
        message(isConflict ? 'Conflicto descartado. Vuelve a abrir el plano para cargar la versión de la nube.' : 'Borrador descartado.');
        await refresh();
      }));
    }
    item.append(title, status, controls);
    return item;
  }

  function ensureMenuNotice() {
    let notice = document.getElementById('mainMenuCloudNotice');
    if (notice) return notice;
    const container = document.querySelector('#viewMainMenu > .p-3');
    if (!container) return null;
    notice = document.createElement('div');
    notice.id = 'mainMenuCloudNotice';
    notice.className = 'cloud-pending-notice mb-3';
    notice.setAttribute('role', 'status');
    notice.hidden = true;
    const anchor = document.getElementById('appAuthError');
    if (anchor) anchor.after(notice);
    else container.prepend(notice);
    return notice;
  }

  function renderMenuNotice(view) {
    const notice = ensureMenuNotice();
    if (!notice) return;
    const rows = view?.rows || [];
    const drafts = view?.drafts || [];
    const conflicts = rows.filter(row => row.state === 'conflict');
    const pendingUploads = rows.filter(row => row.kind === 'project' && row.state !== 'conflict');
    const otherPending = rows.filter(row => row.kind !== 'project' && row.state !== 'conflict');
    notice.classList.remove('is-conflict', 'is-pending');
    notice.replaceChildren();
    if (conflicts.length) {
      notice.classList.add('is-conflict');
      const name = conflicts[0].name || 'un plano';
      const text = document.createElement('p');
      text.className = 'mb-2 small fw-semibold';
      text.textContent = `Conflicto con la nube: otro usuario guardó cambios en «${name}». Revisa los cambios pendientes para no perder el trabajo del otro usuario.`;
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn btn-danger btn-sm';
      btn.textContent = 'Revisar cambios';
      btn.onclick = () => open();
      notice.append(text, btn);
      notice.hidden = false;
      return;
    }
    const total = pendingUploads.length + otherPending.length + drafts.length;
    if (!total) {
      notice.hidden = true;
      return;
    }
    notice.classList.add('is-pending');
    const text = document.createElement('p');
    text.className = 'mb-2 small fw-semibold';
    text.textContent = pendingUploads.length || otherPending.length
      ? `Hay ${pendingUploads.length + otherPending.length} cambio(s) o plano(s) que no terminaron de subirse a la nube. Se subirán automáticamente cuando haya conexión.`
      : `Tienes ${drafts.length} borrador(es) guardado(s) en este dispositivo sin subir a la nube.`;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'btn btn-warning btn-sm';
    btn.textContent = 'Ver pendientes';
    btn.onclick = () => open();
    notice.append(text, btn);
    notice.hidden = false;
  }

  async function refreshMenuNotice() {
    try {
      const view = await state();
      renderMenuNotice(view);
    } catch (_) {
      const notice = document.getElementById('mainMenuCloudNotice');
      if (notice) notice.hidden = true;
    }
  }

  async function refresh() {
    if (!dialog.open) return;
    try {
      const view = await state();
      renderMenuNotice(view);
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
          `${row.error || 'Otro usuario aplicó cambios en la nube.'} Puedes exportar tu copia antes de descartar.` :
          row.state === 'uploading' ? 'Publicación en curso' : 'Pendiente de subir a la nube'));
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

  const versionCorners = (() => {
    const createWidget = variant => {
      const container = document.createElement('div');
      container.className = `native-version-corner native-version-corner--${variant}`;
      const versionTag = document.createElement('span');
      versionTag.className = 'native-version-tag d-none';
      versionTag.setAttribute('aria-label', 'Versión instalada');
      const updateButton = document.createElement('button');
      updateButton.type = 'button';
      updateButton.className = 'btn btn-primary btn-sm native-version-update d-none';
      updateButton.textContent = 'Actualizar';
      updateButton.onclick = () => {
        open();
        installUpdate();
      };
      container.append(versionTag, updateButton);
      return {container, versionTag, updateButton};
    };

    const widgets = [];
    const loginView = document.querySelector('#viewLogin');
    if (loginView) {
      const widget = createWidget('login');
      loginView.prepend(widget.container);
      widgets.push(widget);
    }
    const menuHeader = document.querySelector('#viewMainMenu > .app-header');
    if (menuHeader) {
      const widget = createWidget('header');
      const userMenu = menuHeader.querySelector('.user-menu-dropdown');
      if (userMenu) menuHeader.insertBefore(widget.container, userMenu);
      else menuHeader.append(widget.container);
      widgets.push(widget);
    }
    return widgets;
  })();

  function renderVersion(version) {
    if (!version) return;
    const label = String(version).startsWith('v') ? String(version) : `v${version}`;
    for (const {versionTag} of versionCorners) {
      versionTag.textContent = label;
      versionTag.classList.remove('d-none');
    }
  }

  function renderUpdateAvailable(available, nextVersion) {
    $('nativeUpdateInstall').classList.toggle('d-none', !available);
    for (const {updateButton} of versionCorners) {
      updateButton.classList.toggle('d-none', !available);
      if (available) {
        const hint = `Actualizar a Planos Local ${nextVersion}`;
        updateButton.title = hint;
        updateButton.setAttribute('aria-label', hint);
      } else {
        updateButton.removeAttribute('title');
        updateButton.removeAttribute('aria-label');
      }
    }
  }

  function setInstalling(active) {
    $('nativeUpdateInstall').disabled = active;
    for (const {updateButton} of versionCorners) updateButton.disabled = active;
  }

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
      if (update.currentVersion) renderVersion(update.currentVersion);
      else if (!update.available && update.version) renderVersion(update.version);
      renderUpdateAvailable(Boolean(update.available), update.version);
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
    setInstalling(true);
    message('Descargando la actualización. Mantén la app abierta.');
    try {
      const result = await window.planosNative.bridge('install-update');
      message(result.permissionNeeded ? 'Permite instalar desde Planos Local y vuelve a la app.' :
        'Confirma la actualización en el instalador de Android.');
    } catch (error) { message(error.message); }
    finally {
      installing = false;
      setInstalling(false);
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
  window.planosNative.bridge('app-version').then(info => {
    if (info?.version) renderVersion(info.version);
  }).catch(() => {});
  window.addEventListener('load', () => {
    const url = new URL(location.href);
    if (url.searchParams.get('actualizar') === '1') {
      url.searchParams.delete('actualizar');
      history.replaceState(null, '', url);
      checkUpdate();
    } else if (versionCorners.length) checkRelease();
    refreshMenuNotice();
  }, {once: true});
  window.addEventListener('planos-update-resume', () => { if (versionCorners.length) checkRelease(); refreshMenuNotice(); });
  if (versionCorners.length) setInterval(() => { if (!document.hidden) checkRelease(); }, 5 * 60 * 1000);
  window.addEventListener('rel-offline-change', () => { refresh(); refreshMenuNotice(); });
  window.addEventListener('offline', () => { refresh(); refreshMenuNotice(); });
  window.addEventListener('online', () => window.relOffline.sync().catch(() => {}));
})();
