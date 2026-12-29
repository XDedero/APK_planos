(() => {
  function bindDeviceNotifications(notifications) {
    if (!notifications || notifications.dataset.nativeBound === '1') return;
    notifications.dataset.nativeBound = '1';
    const button = notifications.querySelector('button');
    const status = notifications.querySelector('[role="status"]');
    if (!button || !status) return;
    let active, busy = false, refreshPending = false;

    async function update(action) {
      if (busy) {
        if (action === 'state') refreshPending = true;
        return;
      }
      busy = true;
      button.disabled = true;
      if (action !== 'state') status.textContent = 'Guardando…';
      try {
        const state = await window.planosNative.bridge('notifications', { action });
        active = state.active;
        button.textContent = active ? 'Desactivar notificaciones' : 'Activar notificaciones en este dispositivo';
        if (active) status.textContent = 'Notificaciones activadas en este dispositivo.';
        else if (state.blocked) status.textContent = 'Permite las notificaciones en los ajustes de Android.';
        else if (action === 'disable') status.textContent = 'Notificaciones desactivadas en este dispositivo.';
        else if (action === 'enable') status.textContent = 'Acepta el permiso de Android para recibir avisos.';
        else status.textContent = 'Recibe avisos aunque la app esté cerrada.';
      } catch (error) {
        status.textContent = error.message;
      } finally {
        busy = false;
        if (refreshPending) {
          refreshPending = false;
          update('state');
        } else button.disabled = false;
      }
    }

    button.addEventListener('click', () => update(active === undefined ? 'state' : active ? 'disable' : 'enable'));
    window.addEventListener('planos-notifications-resume', () => update('state'));
    window.addEventListener('pageshow', event => { if (event.persisted) update('state'); });
    update('state');
  }

  function loadingLabelFor(pathname) {
    if (/\/mantencion\/?$|\/informar\/?$/.test(pathname)) return 'Enviando…';
    if (/\/contrasena\/?$/.test(pathname)) return 'Guardando…';
    return 'Procesando…';
  }

  function progressLabelFor(form, submitter) {
    if (submitter?.dataset?.actionProgressLabel) {
      return submitter.dataset.actionProgressLabel;
    }
    const repairDecision = form.elements?.repair_decision?.value || '';
    const maintenanceDecision = form.elements?.maintenance_decision?.value || '';
    if (repairDecision) {
      if (repairDecision === 'accept' && maintenanceDecision === 'accept') return 'Confirmando arreglo y mantención…';
      if (repairDecision === 'accept' && maintenanceDecision === 'reject') return 'Confirmando revisión del arreglo…';
      if (repairDecision === 'accept') return 'Confirmando arreglo…';
      if (repairDecision === 'reject' && maintenanceDecision === 'accept') return 'Confirmando revisión del arreglo…';
      if (repairDecision === 'reject') return 'Rechazando arreglo…';
    }
    return form.dataset?.actionProgressLabel || 'Procesando…';
  }

  function startNativeActionProgress(form, submitter) {
    if (!form?.matches?.('[data-action-progress-form]') || typeof document.createElement !== 'function') {
      return () => {};
    }
    form.querySelector?.('[data-action-progress]')?.remove?.();
    const bar = document.createElement('div');
    bar.className = 'inbox-action-progress';
    if (bar.dataset) bar.dataset.actionProgress = '';
    bar.setAttribute?.('role', 'status');
    bar.setAttribute?.('aria-live', 'polite');

    const head = document.createElement('div');
    head.className = 'inbox-action-progress-head';

    const label = document.createElement('span');
    label.className = 'inbox-action-progress-label';
    label.textContent = progressLabelFor(form, submitter);

    const timer = document.createElement('span');
    timer.className = 'inbox-action-progress-timer';
    timer.textContent = '0,0 s';

    const track = document.createElement('div');
    track.className = 'inbox-action-progress-track';
    track.setAttribute?.('aria-hidden', 'true');

    const fill = document.createElement('span');
    fill.className = 'inbox-action-progress-fill';

    track.append?.(fill);
    head.append?.(label, timer);
    bar.append?.(head, track);
    form.append?.(bar);

    const nowMs = () => (typeof performance !== 'undefined' && typeof performance.now === 'function' ? performance.now() : Date.now());
    const startedAt = nowMs();
    const setInt = typeof setInterval === 'function' ? setInterval : null;
    const clearInt = typeof clearInterval === 'function' ? clearInterval : null;
    const intervalId = setInt
      ? setInt(() => {
        const seconds = Math.max(0, (nowMs() - startedAt) / 1000);
        timer.textContent = `${seconds.toFixed(1).replace('.', ',')} s`;
      }, 100)
      : null;

    return () => {
      if (intervalId !== null && clearInt) clearInt(intervalId);
      bar.remove?.();
    };
  }

  document.addEventListener('cancel', event => {
    const target = event.target;
    if (typeof HTMLDialogElement === 'function' && target instanceof HTMLDialogElement
        && target.querySelector?.('form[data-sending="true"]')) {
      event.preventDefault();
    }
  }, true);

  const INBOX_PICKER_KEY = 'planos.inboxPickerContext.v1';
  const INBOX_DRAFT_DB = 'planos-inbox-drafts';
  const INBOX_DRAFT_STORE = 'files';
  const INBOX_DRAFT_TTL_MS = 600_000;
  let inboxRestoreInFlight = false;
  let activeRestoreContext = null;
  let restoringInput = false;

  function inboxReportForm(element) {
    const form = element?.closest?.('form');
    if (!form || !(form instanceof HTMLFormElement)) return null;
    let pathname = '';
    try { pathname = new URL(form.action, location.origin).pathname; } catch { return null; }
    if (form.matches('[data-maintenance-submit]') || /^\/notificaciones\/\d+\/mantencion\/?$/.test(pathname)) {
      return { form, formAction: pathname, formKind: 'maintenance' };
    }
    if (/^\/notificaciones\/arreglos\/[^/]+\/informar\/?$/.test(pathname)) {
      return { form, formAction: pathname, formKind: 'repair' };
    }
    return null;
  }

  function openDraftDb() {
    return new Promise(resolve => {
      if (typeof indexedDB === 'undefined') { resolve(null); return; }
      try {
        const req = indexedDB.open(INBOX_DRAFT_DB, 1);
        req.onupgradeneeded = () => {
          const db = req.result;
          if (!db.objectStoreNames.contains(INBOX_DRAFT_STORE)) {
            db.createObjectStore(INBOX_DRAFT_STORE);
          }
        };
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => resolve(null);
      } catch {
        resolve(null);
      }
    });
  }

  async function saveDraftFiles(formAction, inputName, fileList) {
    const db = await openDraftDb();
    if (!db) return;
    const key = `${formAction}::${inputName}`;
    try {
      const files = Array.from(fileList || []).slice(0, 3).map(file => ({
        name: file.name || 'imagen.jpg',
        type: file.type || 'image/jpeg',
        blob: file,
        savedAt: Date.now(),
      }));
      await new Promise(resolve => {
        const tx = db.transaction(INBOX_DRAFT_STORE, 'readwrite');
        const store = tx.objectStore(INBOX_DRAFT_STORE);
        if (files.length) store.put(files, key);
        else store.delete(key);
        tx.oncomplete = tx.onerror = tx.onabort = () => resolve();
      });
    } catch { /* Graceful fallback when IndexedDB is unavailable */ }
    finally { try { db.close(); } catch {} }
  }

  async function readDraftFiles(formAction, inputName) {
    const db = await openDraftDb();
    if (!db) return [];
    const key = `${formAction}::${inputName}`;
    try {
      const entries = await new Promise(resolve => {
        const tx = db.transaction(INBOX_DRAFT_STORE, 'readonly');
        const req = tx.objectStore(INBOX_DRAFT_STORE).get(key);
        req.onsuccess = () => resolve(Array.isArray(req.result) ? req.result : []);
        req.onerror = () => resolve([]);
      });
      const cutoff = Date.now() - 3_600_000;
      return entries
        .filter(item => item?.blob && Number(item.savedAt || 0) >= cutoff)
        .map(item => new File([item.blob], item.name || 'imagen.jpg', { type: item.type || item.blob.type || 'image/jpeg' }));
    } catch {
      return [];
    } finally {
      try { db.close(); } catch {}
    }
  }

  async function clearFormDraftFiles(formAction) {
    const db = await openDraftDb();
    if (!db) return;
    try {
      await new Promise(resolve => {
        const tx = db.transaction(INBOX_DRAFT_STORE, 'readwrite');
        const store = tx.objectStore(INBOX_DRAFT_STORE);
        for (const name of ['images', 'maintenance_images']) {
          store.delete(`${formAction}::${name}`);
        }
        tx.oncomplete = tx.onerror = tx.onabort = () => resolve();
      });
    } catch {}
    finally { try { db.close(); } catch {} }
  }

  async function pruneOldDraftFiles() {
    const db = await openDraftDb();
    if (!db) return;
    try {
      const cutoff = Date.now() - 3_600_000;
      await new Promise(resolve => {
        const tx = db.transaction(INBOX_DRAFT_STORE, 'readwrite');
        const store = tx.objectStore(INBOX_DRAFT_STORE);
        const req = store.openCursor();
        req.onsuccess = () => {
          const cursor = req.result;
          if (!cursor) return;
          const entries = Array.isArray(cursor.value) ? cursor.value : [];
          if (!entries.length || entries.every(e => Number(e?.savedAt || 0) < cutoff)) {
            cursor.delete();
          }
          cursor.continue();
        };
        tx.oncomplete = tx.onerror = tx.onabort = () => resolve();
      });
    } catch {}
    finally { try { db.close(); } catch {} }
  }

  function serializeInboxForm(info, inputName, pending) {
    const { form, formAction, formKind } = info;
    const fields = {};
    for (const name of ['title', 'description', 'performed_on', 'maintenance_title', 'maintenance_description']) {
      const el = form.elements.namedItem(name);
      if (el && typeof el.value === 'string') fields[name] = el.value;
    }
    const fullCheck = form.elements.namedItem('full_maintenance');
    let selectedParts = [];
    const pickerHidden = form.querySelector('[data-picker-input]');
    if (pickerHidden) {
      try {
        const parsed = JSON.parse(pickerHidden.dataset.selectedMeta || pickerHidden.value || '[]');
        if (Array.isArray(parsed)) selectedParts = parsed;
      } catch {}
    }
    const dialog = form.closest('dialog');
    const card = form.closest('article[data-notice-id]');
    return {
      version: 1,
      formAction,
      formKind,
      inputName: inputName || 'images',
      pending: Boolean(pending),
      dialogId: dialog?.id || '',
      noticeId: card?.dataset?.noticeId || '',
      fields,
      fullMaintenance: Boolean(fullCheck?.checked),
      selectedParts,
      savedAt: Date.now(),
    };
  }

  function persistInboxContext(context) {
    try {
      const raw = JSON.stringify(context);
      localStorage.setItem(INBOX_PICKER_KEY, raw);
      if (window.planosNative?.bridge && raw.length <= 32 * 1024) {
        window.planosNative.bridge('set-picker-context', { context: raw }).catch(() => {});
      }
    } catch {}
  }

  function clearInboxContext() {
    activeRestoreContext = null;
    try { localStorage.removeItem(INBOX_PICKER_KEY); } catch {}
    if (window.planosNative?.bridge) {
      window.planosNative.bridge('set-picker-context', { context: '' }).catch(() => {});
    }
  }

  function parseInboxContext(raw) {
    if (!raw) return null;
    try {
      const ctx = typeof raw === 'string' ? JSON.parse(raw) : raw;
      if (!ctx || ctx.version !== 1 || typeof ctx.formAction !== 'string' || !ctx.formAction.startsWith('/notificaciones/')) {
        return null;
      }
      if (Date.now() - Number(ctx.savedAt || 0) > INBOX_DRAFT_TTL_MS) return null;
      return ctx;
    } catch {
      return null;
    }
  }

  function readLocalInboxContext() {
    try { return parseInboxContext(localStorage.getItem(INBOX_PICKER_KEY)); }
    catch { return null; }
  }

  function waitForInboxPickedReady() {
    return new Promise(resolve => {
      let settled = false;
      let timer = null;
      const finish = () => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        window.removeEventListener('planos-picked-file-ready', finish);
        document.removeEventListener('visibilitychange', onVis);
        resolve();
      };
      const arm = () => {
        if (!document.hidden && timer === null) timer = setTimeout(finish, 4000);
      };
      const onVis = () => arm();
      window.addEventListener('planos-picked-file-ready', finish, { once: true });
      document.addEventListener('visibilitychange', onVis);
      arm();
    });
  }

  function assignFilesToInput(input, files) {
    if (!input || typeof DataTransfer !== 'function') return false;
    const limit = input.multiple ? 3 : 1;
    const chosen = files.slice(0, limit);
    const transfer = new DataTransfer();
    for (const file of chosen) transfer.items.add(file);
    input.files = transfer.files;
    let note = input.parentElement?.querySelector('[data-restored-files-note]');
    if (!chosen.length) {
      note?.remove();
      return true;
    }
    if (!note && input.parentElement) {
      note = document.createElement('p');
      note.className = 'small text-success mb-0 mt-1';
      note.dataset.restoredFilesNote = '1';
      input.parentElement.append(note);
    }
    if (note) {
      note.textContent = chosen.length === 1
        ? `Imagen adjunta: ${chosen[0].name}`
        : `${chosen.length} imágenes adjuntas: ${chosen.map(f => f.name).join(', ')}`;
    }
    restoringInput = true;
    try { input.dispatchEvent(new Event('change', { bubbles: true })); }
    finally { restoringInput = false; }
    return true;
  }

  function findInboxFormByAction(actionPath) {
    const normalized = actionPath.replace(/\/+$/, '');
    for (const form of document.querySelectorAll('#maintenanceInbox form')) {
      try {
        const path = new URL(form.action, location.origin).pathname.replace(/\/+$/, '');
        if (path === normalized) return form;
      } catch {}
    }
    return null;
  }

  async function applyInboxRestore(context, pickedFiles) {
    const form = findInboxFormByAction(context.formAction);
    if (!form) return false;
    const details = form.closest('details');
    if (details) {
      details.open = true;
      details.scrollIntoView?.({ block: 'nearest' });
    }
    const dialog = form.closest('dialog');
    if (dialog && !dialog.open) {
      try { dialog.showModal(); } catch {}
    }
    const fullCheck = form.elements.namedItem('full_maintenance');
    if (fullCheck && typeof context.fullMaintenance === 'boolean') {
      fullCheck.checked = context.fullMaintenance;
      restoringInput = true;
      try { fullCheck.dispatchEvent(new Event('change', { bubbles: true })); }
      finally { restoringInput = false; }
    }
    for (const [name, value] of Object.entries(context.fields || {})) {
      const field = form.elements.namedItem(name);
      if (field && typeof value === 'string') field.value = value;
    }
    if (Array.isArray(context.selectedParts) && context.selectedParts.length) {
      const picker = form.querySelector('[data-spare-part-picker]');
      if (picker) {
        picker.dispatchEvent(new CustomEvent('spare-parts:restore', { bubbles: true, detail: context.selectedParts }));
      }
    }
    const desiredName = context.inputName || 'images';
    const fileInputs = Array.from(form.querySelectorAll('input[type="file"]'));
    const targetInput = fileInputs.find(input => input.name === desiredName) || null;
    if (targetInput && pickedFiles.length) {
      assignFilesToInput(targetInput, pickedFiles);
      await saveDraftFiles(context.formAction, targetInput.name, targetInput.files);
    }
    for (const otherInput of fileInputs) {
      if (otherInput === targetInput || otherInput.files?.length) continue;
      const saved = await readDraftFiles(context.formAction, otherInput.name);
      if (saved.length) assignFilesToInput(otherInput, saved);
    }
    return true;
  }

  async function restoreInboxPicker() {
    if (inboxRestoreInFlight) return false;
    const localCtx = readLocalInboxContext();
    const currentPath = typeof location !== 'undefined' && typeof location.pathname === 'string'
      ? location.pathname
      : '';
    const onInboxPage = currentPath.replace(/\/+$/, '') === '/notificaciones';
    if (!activeRestoreContext && !localCtx && !onInboxPage) return false;

    // If Android returned to "/" despite a saved inbox picker context, navigate straight to /notificaciones/
    // without consuming the staged native file so the inbox page restores everything cleanly.
    if (!onInboxPage && localCtx?.pending) {
      location.replace('/notificaciones/');
      return true;
    }

    inboxRestoreInFlight = true;
    let tokensToClear = [];
    try {
      if (activeRestoreContext) {
        const applied = await applyInboxRestore(activeRestoreContext.context, activeRestoreContext.files);
        if (applied) {
          tokensToClear = activeRestoreContext.tokens;
          clearInboxContext();
          return true;
        }
        return false;
      }

      let nativeResult = null;
      if (window.planosNative?.bridge && (localCtx?.pending || onInboxPage)) {
        nativeResult = await window.planosNative.bridge('consume-picked-file').catch(() => null);
        if (nativeResult?.pending) {
          await waitForInboxPickedReady();
          nativeResult = await window.planosNative.bridge('consume-picked-file').catch(() => null);
        }
      }
      if (nativeResult?.pending) return false;

      const context = localCtx || parseInboxContext(nativeResult?.context);
      const rawFiles = Array.isArray(nativeResult?.files) && nativeResult.files.length
        ? nativeResult.files
        : (nativeResult?.file ? [nativeResult.file] : []);
      tokensToClear = rawFiles.map(item => item?.token).filter(Boolean);

      if (!context) {
        if (tokensToClear.length && window.planosNative?.bridge) {
          window.planosNative.bridge('clear-picked-file', { tokens: tokensToClear }).catch(() => {});
        }
        return false;
      }

      const shouldRestore = Boolean(
        nativeResult?.recreated || rawFiles.length || nativeResult?.cancelled || context.pending,
      );
      if (!shouldRestore) {
        clearInboxContext();
        return false;
      }

      const fetchedFiles = [];
      if (!nativeResult?.cancelled) {
        for (const meta of rawFiles) {
          if (!meta?.url) continue;
          try {
            const resp = await fetch(meta.url, { cache: 'no-store' });
            if (!resp.ok) continue;
            const blob = await resp.blob();
            fetchedFiles.push(new File([blob], meta.name || 'imagen.jpg', {
              type: meta.mime || blob.type || 'image/jpeg',
            }));
          } catch {}
        }
      }

      if (tokensToClear.length && window.planosNative?.bridge) {
        window.planosNative.bridge('clear-picked-file', { tokens: tokensToClear }).catch(() => {});
        tokensToClear = [];
      }

      const applied = await applyInboxRestore(context, fetchedFiles);
      if (applied) {
        clearInboxContext();
        return true;
      }
      activeRestoreContext = { context, files: fetchedFiles, tokens: [] };
      return false;
    } finally {
      if (tokensToClear.length && window.planosNative?.bridge) {
        window.planosNative.bridge('clear-picked-file', { tokens: tokensToClear }).catch(() => {});
      }
      inboxRestoreInFlight = false;
    }
  }

  document.addEventListener('click', event => {
    const fileInput = event.target?.closest?.('input[type="file"]');
    if (!fileInput) return;
    const info = inboxReportForm(fileInput);
    if (!info) return;
    persistInboxContext(serializeInboxForm(info, fileInput.name || 'images', true));
  }, true);

  document.addEventListener('change', event => {
    if (restoringInput) return;
    const target = event.target;
    const info = inboxReportForm(target);
    if (!info) return;
    if (target.matches?.('input[type="file"]')) {
      saveDraftFiles(info.formAction, target.name || 'images', target.files);
      clearInboxContext();
    } else {
      const current = readLocalInboxContext();
      if (current?.pending) {
        persistInboxContext(serializeInboxForm(info, current.inputName || 'images', true));
      }
    }
  }, true);

  document.addEventListener('cancel', event => {
    const target = event.target;
    if (!target?.matches?.('input[type="file"]')) return;
    if (inboxReportForm(target)) clearInboxContext();
  }, true);
  window.addEventListener('planos-picker-closed', () => {
    if (readLocalInboxContext()?.pending) clearInboxContext();
  });

  bindDeviceNotifications(document.getElementById('deviceNotifications'));
  document.addEventListener('inbox-device-ready', event => {
    bindDeviceNotifications(event.detail || document.getElementById('deviceNotifications'));
  });
  document.addEventListener('inbox-content-updated', () => {
    if (activeRestoreContext || readLocalInboxContext()?.pending) restoreInboxPicker();
  });
  window.addEventListener('planos-picked-file-ready', () => { restoreInboxPicker(); });
  pruneOldDraftFiles();
  const observedInboxContent = document.getElementById('inboxContent');
  if (observedInboxContent && typeof MutationObserver === 'function') {
    new MutationObserver(() => {
      if (activeRestoreContext || readLocalInboxContext()?.pending) restoreInboxPicker();
    }).observe(observedInboxContent, { childList: true });
  }
  restoreInboxPicker();
  document.addEventListener('submit', async event => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || form.method.toLowerCase() !== 'post' || form.id === 'loginForm') return;
    const pathname = new URL(form.action, location.origin).pathname;
    if (!/\/notificaciones\/|\/desperfectos\/historial\/|\/mi-cuenta\/contrasena\//.test(pathname)) return;
    const dismissMatch = pathname.match(/\/notificaciones\/(\d+)\/eliminar\/?$/);
    const isDismiss = form.hasAttribute('data-dismiss-form') || !!dismissMatch;
    event.preventDefault();
    if (isDismiss) event.stopPropagation();
    if (form.dataset.sending) return;
    form.dataset.sending = 'true';
    const body = new FormData(form, event.submitter);
    if (event.submitter?.name && !body.has(event.submitter.name)) {
      body.append(event.submitter.name, event.submitter.value || '');
    }
    const modal = form.closest?.('dialog');
    const dialogRoot = modal && modal.id !== 'inboxPanel' ? modal : null;
    const buttonStates = new Map();
    const lockButton = button => {
      if (!button || buttonStates.has(button)) return;
      buttonStates.set(button, { text: button.textContent, disabled: Boolean(button.disabled) });
      button.disabled = true;
    };
    for (const button of form.querySelectorAll('button[type="submit"], button[data-close-dialog]')) lockButton(button);
    if (dialogRoot) {
      for (const button of dialogRoot.querySelectorAll('button[data-close-dialog]')) lockButton(button);
    }
    const submitButtons = form.querySelectorAll('button[type="submit"]');
    const activeButton = (event.submitter && event.submitter.tagName === 'BUTTON' ? event.submitter : null)
      || submitButtons[0]
      || null;
    if (!isDismiss && activeButton) {
      lockButton(activeButton);
      activeButton.textContent = loadingLabelFor(pathname);
      if (typeof document.createElement === 'function' && typeof activeButton.prepend === 'function') {
        const spinner = document.createElement('span');
        spinner.className = 'spinner-border spinner-border-sm me-1';
        spinner.setAttribute?.('role', 'status');
        spinner.setAttribute?.('aria-hidden', 'true');
        activeButton.prepend(spinner);
      }
    }
    const status = document.createElement('p');
    status.className = 'text-danger small mb-0 mt-2';
    status.setAttribute('role', 'alert');
    status.dataset.nativeStatus = 'true';
    const noticeId = form.dataset.noticeId || (dismissMatch ? dismissMatch[1] : '');
    const card = isDismiss ? form.closest('article.management-card') : null;
    const list = card ? card.parentElement : null;
    const nextSibling = card ? card.nextSibling : null;
    const dismissed = window.__planosInboxDismissed || (window.__planosInboxDismissed = new Set());
    if (isDismiss) {
      (card || form).querySelector('[data-native-status]')?.remove();
      if (noticeId) dismissed.add(String(noticeId));
      if (card && list) {
        card.remove();
        const hasVisible = Boolean(
          list.querySelector('article.management-card:not([hidden])')
          || document.getElementById('maintenanceInbox')?.querySelector('[data-review-item]'),
        );
        const existingEmpty = list.querySelector('[data-inbox-empty]');
        if (existingEmpty) {
          existingEmpty.hidden = hasVisible;
        } else if (!hasVisible) {
          const empty = document.createElement('p');
          empty.className = 'management-card mb-0';
          empty.dataset.inboxEmpty = 'true';
          empty.dataset.nativeCreated = '1';
          empty.textContent = 'Aún no tienes notificaciones.';
          list.append(empty);
        }
      }
    } else {
      form.querySelector('[data-native-status]')?.remove();
      document.dispatchEvent(new CustomEvent('planos-inbox-submit-start'));
    }
    const stopActionProgress = !isDismiss ? startNativeActionProgress(form, event.submitter) : () => {};
    try {
      const response = await fetch(form.action, {
        method: 'POST', body, headers: {'X-CSRFToken': body.get('csrfmiddlewaretoken') || ''},
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || 'No se pudo confirmar la operación.');
      if (!isDismiss) {
        clearFormDraftFiles(pathname);
        clearInboxContext();
        for (const note of form.querySelectorAll('[data-restored-files-note]')) note.remove();
        const panel = document.getElementById('inboxPanel');
        const nextUrl = result?.url ? new URL(result.url, location.origin) : null;
        if (panel?.open && nextUrl?.pathname === '/notificaciones/') {
          let nextHtml = typeof result?.html === 'string' ? result.html : '';
          let nextRevision = typeof result?.revision === 'string' ? result.revision : '';
          let nextSynced = Boolean(result?.synced);
          const isQueuedOffline = response.status === 202;
          const inboxEl = document.getElementById('maintenanceInbox');
          const syncUrlBase = inboxEl?.dataset?.syncUrl || '';
          const currentRev = inboxEl?.querySelector?.('[data-inbox-content]')?.dataset?.revision || '';
          if (!isQueuedOffline && navigator.onLine !== false && syncUrlBase) {
            const syncUrl = new URL(syncUrlBase, location.origin);
            syncUrl.searchParams.set('revision', currentRev);
            const controller = typeof AbortController === 'function' ? new AbortController() : null;
            const timer = controller ? setTimeout(() => controller.abort(), 8000) : null;
            try {
              const syncResp = await fetch(syncUrl, {
                cache: 'no-store',
                credentials: 'same-origin',
                ...(controller ? { signal: controller.signal } : {}),
              });
              const syncData = syncResp?.ok ? await syncResp.json().catch(() => null) : null;
              if (syncData && syncData.changed && typeof syncData.html === 'string') {
                nextHtml = syncData.html;
                nextRevision = typeof syncData.revision === 'string' ? syncData.revision : nextRevision;
                nextSynced = true;
              }
            } catch (_) {
              // Keep locally patched HTML returned by the POST when sync times out or drops.
            } finally {
              if (timer !== null) clearTimeout(timer);
            }
          }
          if (dialogRoot && dialogRoot.open) dialogRoot.close();
          const details = form.closest?.('details');
          if (details) details.open = false;
          if (typeof form.reset === 'function') form.reset();
          document.dispatchEvent(new CustomEvent('planos-inbox-refresh', {
            detail: { html: nextHtml, revision: nextRevision, synced: nextSynced },
          }));
        } else {
          if (dialogRoot && dialogRoot.open) dialogRoot.close();
          const details = form.closest?.('details');
          if (details) details.open = false;
          if (typeof form.reset === 'function') form.reset();
          location.assign(result.url);
        }
      }
    } catch (error) {
      if (isDismiss) {
        if (noticeId) dismissed.delete(String(noticeId));
        if (card && list) {
          const existingEmpty = list.querySelector('[data-inbox-empty]');
          if (existingEmpty) {
            if (existingEmpty.dataset.nativeCreated === '1') existingEmpty.remove();
            else existingEmpty.hidden = true;
          }
          if (nextSibling && nextSibling.parentElement === list) list.insertBefore(card, nextSibling);
          else list.append(card);
        }
        status.textContent = error.message;
        (card || form).append(status);
      } else {
        document.dispatchEvent(new CustomEvent('planos-inbox-submit-error'));
        status.textContent = error.message;
        form.append(status);
      }
      for (const [button, state] of buttonStates.entries()) {
        button.disabled = state.disabled;
        button.textContent = state.text;
      }
    } finally {
      stopActionProgress();
      delete form.dataset.sending;
    }
  }, true);
})();
