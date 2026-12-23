(() => {
  async function state() {
    const response = await fetch('/api/native/state/');
    if (!response.ok) throw new Error('No se pudo consultar el trabajo de este dispositivo.');
    return response.json();
  }
  function samePlanIdentity(a, b) {
    if (!a || !b) return false;
    if (a.kind && b.kind && a.kind !== b.kind) return false;
    const keyA = a.cloud_key || '', keyB = b.cloud_key || '';
    const origA = a.cloud_origin || '', origB = b.cloud_origin || '';
    if (keyA && keyB) return keyA === keyB;
    if (origA && origB) return origA === origB;
    if (keyA || origA || keyB || origB) return false;
    return a.plan_id != null && b.plan_id != null && a.plan_id === b.plan_id;
  }
  async function purgeByTombstones(tombstones) {
    if (!Array.isArray(tombstones) || !tombstones.length) return 0;
    const deletedKeys = new Set();
    const deletedOrigins = new Set();
    for (const item of tombstones) {
      if (!item || typeof item !== 'object') continue;
      if (item.cloud_key) deletedKeys.add(item.cloud_key);
      if (item.cloud_origin) deletedOrigins.add(item.cloud_origin);
    }
    if (!deletedKeys.size && !deletedOrigins.size) return 0;
    const rows = await window.relOffline.downloadedPlans().catch(() => []);
    const matchedRows = (rows || []).filter(row => (row.cloud_key && deletedKeys.has(row.cloud_key))
      || (row.cloud_origin && deletedOrigins.has(row.cloud_origin)));
    if (!matchedRows.length) return 0;
    const pendingState = await window.relOffline.state().catch(() => null);
    const pendingRows = Array.isArray(pendingState?.rows) ? pendingState.rows : [];
    const normalizePath = (value) => {
      if (typeof value !== 'string' || !value) return '';
      try {
        const base = typeof location !== 'undefined' && location?.href ? location.href : 'http://localhost';
        return new URL(value, base).pathname;
      } catch (_) {
        return value;
      }
    };
    const isProtectedCopy = (row) => {
      if (row.has_pending_changes === true) return true;
      if (['pending', 'uploaded', 'partial', 'error'].includes(row.cloud_status)) return true;
      const rowDetailPath = normalizePath(row.detail_url);
      return pendingRows.some(op => {
        if (!op || typeof op !== 'object' || op.state === 'done') return false;
        const opKey = op.cloud_key || op.entity || '';
        if (row.cloud_key && opKey && (opKey === row.cloud_key || opKey.endsWith('/' + row.cloud_key))) return true;
        const opPlanId = op.original_plan_id ?? op.plan_id;
        if (row.plan_id != null && opPlanId != null && String(opPlanId) === String(row.plan_id)) return true;
        const opDetail = op.detail_url || op.detail || '';
        if (row.detail_url && opDetail && (opDetail === row.detail_url || normalizePath(opDetail) === rowDetailPath)) return true;
        return false;
      });
    };
    let removed = 0;
    for (const row of matchedRows) {
      if (isProtectedCopy(row)) continue;
      try {
        await window.relOffline.clearDownloadedPlan(row);
        removed += 1;
      } catch (_) {}
    }
    if (removed) window.dispatchEvent(new Event('pwa-downloads-changed'));
    return removed;
  }
  function notifyCatalogChanged(detail = {}) {
    window.dispatchEvent(new CustomEvent('pwa-catalog-changed', { detail: { type: 'catalog-changed', ...detail } }));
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
    samePlanIdentity,
    purgeByTombstones,
    notifyCatalogChanged,
    sync:async()=>{busy=true;try{return await window.planosNative.bridge('sync');}finally{busy=false;refresh();refreshMenuNotice();}},
    exportDrafts:async()=>JSON.stringify(await state(),null,2),
    discard:async()=>{throw new Error('Los documentos locales se conservan. Retira una copia desde el listado de planos.');},
    canLogout:async()=>true,
  };
  let busy = false, checkFlight, installing = false;
  const dialog = document.createElement('dialog');
  dialog.className = 'pwa-panel';
  dialog.innerHTML = `
    <header class="d-flex justify-content-between align-items-center gap-2">
      <h2 class="h5 mb-0">Estado y actualizaciones</h2>
      <button type="button" class="btn-close pwa-close" aria-label="Cerrar"></button>
    </header>
    <p id="nativeConnection" class="mt-3"></p>
    <div class="d-flex flex-wrap gap-2">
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
    dialog.showModal();
    refresh();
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
    notice.classList.remove('is-conflict', 'is-pending');
    notice.replaceChildren();
    notice.hidden = true;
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

  function refresh() {
    if (!dialog.open) return;
    $('nativeConnection').textContent = navigator.onLine
      ? 'Conectado. Los cambios se guardan y sincronizan automáticamente con la nube.'
      : 'Sin conexión. Puedes consultar las copias disponibles en este dispositivo.';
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
        workspace?.isBusy?.()) {
      message('Termina la edición en curso antes de actualizar.');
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
