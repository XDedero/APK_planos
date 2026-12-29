/* PDF and DXF share one project, saved-plan library and fullscreen workspace. */
(() => {
    const byId = (id) => document.getElementById(id);
    let active = null, saving = false, deleting = false, full = false, placeholder = null, originalViewport = null;
    let lastSaveState = '';
    let selectedActions = null;
    let previousOverflow = '', fullscreenOwned = false;
    let pickingFile = false;
    let absolute = false, absoluteTimer = null;
    let libraryRequestVersion = 0, libraryLoading = false, librarySignature = null;
    let localRows = [], cloudRows = [], deviceRows = [];
    let ownHistory = false;
    let cloudRequestVersion = 0, cloudLoading = false, cloudLoaded = false, cloudFailed = false, cloudOpening = false, cloudCheckedAt = 0;
    let serverCloudMode = null;
    let localCheckedAt = 0;
    let lastCatalogRevision = '';
    const cloudMessages = {
        local: 'Guardado en este equipo',
        pending: 'Guardado en este equipo. Subiendo a la nube…',
        uploaded: 'Archivos almacenados en la nube. Confirmando el registro en la base de datos…',
        synced: 'Guardado en la base de datos y almacenado en la nube',
        partial: 'Archivos almacenados en la nube. Confirmando el registro en la base de datos…',
        error: 'Guardado en este equipo. No se pudo almacenar en la nube',
    };
    const overlay = document.createElement('section');
    overlay.id = 'planFullscreen';
    overlay.className = 'plan-fullscreen';
    overlay.hidden = true;
    overlay.setAttribute('aria-label', 'Plano en pantalla completa');
    overlay.innerHTML = `<header class="plan-fullscreen-toolbar">
        <button type="button" id="btnExitPlanFullscreen" aria-label="Salir de pantalla completa">← Volver</button>
        <span id="fullscreenPlanName"></span>
        <select id="fullscreenPage" aria-label="Página del plano" hidden></select>
        <button type="button" id="btnPlanFullscreenMenu" aria-label="Menú del plano" aria-expanded="false" aria-controls="fullscreenPlanMenu">⋮</button>
        </header>
        <nav id="fullscreenPlanMenu" class="fullscreen-plan-menu" aria-label="Acciones del plano" hidden>
          <p class="small text-break px-2 py-1 mb-0"><strong>Dueño del plano</strong> · <span id="fullscreenPlanOwner"></span></p>
          <button type="button" data-project-action="add">Agregar botón</button>
          <button type="button" data-project-action="move" id="fullscreenMoveMarker">Mover botón</button>
          <button type="button" data-project-action="saved-motors">Importar pieza guardada</button>
          <button type="button" data-project-action="export">Exportar proyecto</button>
          <button type="button" data-project-action="absolute" id="fullscreenAbsolute">Plano absoluto</button>
          <button type="button" data-project-action="permissions" id="fullscreenPermissions" hidden>Permisos de edición</button>
          <div class="fullscreen-zoom-actions"><button type="button" data-project-action="zoom-out" aria-label="Alejar">−</button><button type="button" data-project-action="fit">Ajustar</button><button type="button" data-project-action="zoom-in" aria-label="Ampliar">+</button></div>
        </nav>
        <button type="button" id="absoluteBack" class="absolute-back" aria-label="Volver a pantalla completa" hidden>← Volver</button>
        <div id="fullscreenPlanViewport" class="fullscreen-plan-viewport"></div>
        <div class="plan-quick-actions" aria-label="Acciones del plano">
          <button type="button" id="fullscreenAddMarker" aria-label="Añadir botón al plano" title="Añadir botón al plano" aria-pressed="false"><i class="bi bi-plus-circle" aria-hidden="true"></i><span>Botón</span></button>
          <button type="button" id="fullscreenMoveMarkerQuick" aria-pressed="false" hidden><i class="bi bi-arrows-move" aria-hidden="true"></i><span>Mover</span></button>
          <button type="button" id="fullscreenEditSectors" aria-pressed="false" hidden><i class="bi bi-bounding-box" aria-hidden="true"></i><span>Editar sectores</span></button>
          <button type="button" id="fullscreenDeletePlan" class="quick-danger" hidden><i class="bi bi-trash" aria-hidden="true"></i><span>Eliminar plano</span></button>
        </div>
        <div id="fullscreenSelection" class="fullscreen-selection" hidden><span id="fullscreenSelectionName"></span><button type="button" id="fullscreenAdjustArea" hidden>Ajustar radio</button></div>
        <p id="fullscreenPlanStatus" class="fullscreen-plan-status" role="status"></p>`;
    document.body.append(overlay);
    const slowSyncBanner = document.createElement('div');
    slowSyncBanner.id = 'cloudSlowSyncBanner';
    slowSyncBanner.className = 'cloud-slow-sync-banner';
    slowSyncBanner.setAttribute('role', 'status');
    slowSyncBanner.setAttribute('aria-live', 'polite');
    slowSyncBanner.hidden = true;
    slowSyncBanner.innerHTML = '<span class="spinner-border spinner-border-sm" aria-hidden="true"></span><span class="cloud-slow-sync-text">Señal lenta: cargando plano de la nube…</span>';
    document.body.append(slowSyncBanner);
    const slowSyncTextEl = slowSyncBanner.querySelector('.cloud-slow-sync-text');
    let slowSyncSeq = 0, slowSyncHideTimer = null;
    function showSlowCloudSync(text = 'Señal lenta: cargando plano de la nube…') {
        slowSyncSeq += 1;
        clearTimeout(slowSyncHideTimer);
        slowSyncHideTimer = null;
        delete slowSyncBanner.dataset.state;
        slowSyncTextEl.textContent = text;
        slowSyncBanner.hidden = false;
        return slowSyncSeq;
    }
    function hideSlowCloudSync(doneText = '') {
        clearTimeout(slowSyncHideTimer);
        if (!doneText) {
            slowSyncBanner.hidden = true;
            delete slowSyncBanner.dataset.state;
            return;
        }
        const seq = slowSyncSeq;
        slowSyncBanner.dataset.state = 'done';
        slowSyncTextEl.textContent = doneText;
        slowSyncBanner.hidden = false;
        slowSyncHideTimer = setTimeout(() => {
            if (slowSyncSeq === seq) {
                slowSyncBanner.hidden = true;
                delete slowSyncBanner.dataset.state;
            }
        }, 1800);
    }
    const conflictBanner = document.createElement('div');
    conflictBanner.id = 'planConflictBanner';
    conflictBanner.className = 'plan-conflict-banner';
    conflictBanner.setAttribute('role', 'alert');
    conflictBanner.hidden = true;
    conflictBanner.innerHTML = `<p class="plan-conflict-text" data-conflict-text></p>
        <div class="plan-conflict-actions">
            <button type="button" class="btn btn-light btn-sm" data-conflict-close>Cerrar</button>
            <button type="button" class="btn btn-danger btn-sm" data-conflict-refresh>Actualizar desde la nube</button>
        </div>`;
    document.body.append(conflictBanner);
    const conflictTextEl = conflictBanner.querySelector('[data-conflict-text]');
    const conflictRefreshBtn = conflictBanner.querySelector('[data-conflict-refresh]');
    const conflictCloseBtn = conflictBanner.querySelector('[data-conflict-close]');
    let conflictState = null;
    let resumeSyncLastAt = 0;
    function hidePlanConflict() {
        conflictState = null;
        conflictBanner.hidden = true;
        conflictTextEl.textContent = '';
        conflictRefreshBtn.disabled = false;
        conflictRefreshBtn.textContent = 'Actualizar desde la nube';
    }
    function showPlanConflict(plan, info = {}) {
        if (!plan) return;
        const discardUrl = info.conflict_discard_url || info.discard_url || '';
        if (!discardUrl) return;
        conflictState = {
            plan,
            cloudKey: plan.cloud_key || '',
            discardUrl,
            refreshUrl: info.refresh_url || plan.refresh_url || '',
        };
        conflictTextEl.textContent = info.conflict_error || info.error || 'El proyecto cambió en la nube. Actualiza el plano para seguir subiendo botones.';
        conflictRefreshBtn.disabled = false;
        conflictRefreshBtn.textContent = 'Actualizar desde la nube';
        conflictBanner.hidden = false;
    }
    async function checkPlanConflicts(plan = active?.plan) {
        if (!plan || !appState.user) return false;
        try {
            const state = await request('/api/native/state/');
            const row = (state.rows || []).find(item => item.kind === 'project' && item.state === 'conflict'
                && ((plan.cloud_key && item.entity === plan.cloud_key) || (plan.id && item.plan_id === plan.id)));
            if (row && row.discard_url) {
                showPlanConflict(plan, {
                    conflict_discard_url: row.discard_url,
                    conflict_error: row.error || 'El proyecto cambió en la nube. Actualiza el plano para seguir subiendo botones.',
                    refresh_url: plan.refresh_url,
                });
                return true;
            }
            if (conflictState && (!plan.cloud_key || conflictState.cloudKey === plan.cloud_key)) {
                hidePlanConflict();
            }
        } catch (_) {}
        return false;
    }
    conflictCloseBtn.addEventListener('click', hidePlanConflict);
    conflictRefreshBtn.addEventListener('click', async () => {
        if (!conflictState) return;
        const target = conflictState;
        conflictRefreshBtn.disabled = true;
        conflictRefreshBtn.textContent = 'Actualizando…';
        try {
            await request(target.discardUrl, { method: 'POST' });
        } catch (err) {
            if (err?.status !== 404) {
                conflictTextEl.textContent = err?.message || 'No se pudo actualizar el plano desde la nube.';
                conflictRefreshBtn.disabled = false;
                conflictRefreshBtn.textContent = 'Actualizar desde la nube';
                return;
            }
        }
        try {
            const refreshUrl = target.refreshUrl || active?.plan?.refresh_url;
            if (refreshUrl) {
                const data = await request(refreshUrl, { method: 'POST' });
                const current = active;
                if (current && (!target.cloudKey || current.plan?.cloud_key === target.cloudKey)) {
                    applyLivePlan(current, data.plan || data);
                }
            }
            hidePlanConflict();
            listSaved({ quiet: true }).catch(() => {});
            status('Plano actualizado desde la nube.');
        } catch (err) {
            conflictTextEl.textContent = err?.message || 'No se pudo actualizar el plano desde la nube.';
            conflictRefreshBtn.disabled = false;
            conflictRefreshBtn.textContent = 'Actualizar desde la nube';
        }
    });
    const fullMenu = byId('fullscreenPlanMenu');
    const permissionDialog = document.createElement('dialog');
    permissionDialog.className = 'app-confirm plan-permissions-dialog';
    permissionDialog.setAttribute('aria-label', 'Permisos de edición del plano');
    permissionDialog.innerHTML = `<h2>Permisos de edición</h2><p><strong>Edición total</strong> permite cambiar el plano y mover sus botones. <strong>Solo agregar</strong> permite añadir y guardar botones y sectores. <strong>Solo en sector</strong> permite agregar botones únicamente dentro del sector elegido.</p>
        <div class="plan-permission-users"></div><p class="plan-permission-status" role="status"></p>
        <div class="app-confirm-actions"><button type="button" class="btn btn-light" data-permission-close>Cancelar</button><button type="button" class="btn btn-primary" data-permission-save>Aplicar permisos</button></div>`;
    document.body.append(permissionDialog);
    permissionDialog.querySelector('[data-permission-close]').onclick = () => permissionDialog.close();
    function permissionUserLabel(account) {
        const raw = String(account?.name || '').trim();
        if (raw && raw !== 'company_owner' && !raw.startsWith('company_member_')) return raw;
        const rut = String(account?.rut || '').trim();
        if (rut) return rut;
        const username = String(account?.username || '').trim();
        if (username && username !== 'company_owner' && !username.startsWith('company_member_')) return username;
        return 'Usuario';
    }
    async function managePermissions() {
        if (!active || !rights().can_manage_plan_permissions || isBusy()) return;
        const current = active, user = appState.user?.id;
        const list = permissionDialog.querySelector('.plan-permission-users');
        const feedback = permissionDialog.querySelector('.plan-permission-status');
        const save = permissionDialog.querySelector('[data-permission-save]');
        list.replaceChildren(); feedback.textContent = 'Cargando usuarios…'; save.disabled = true;
        if (!permissionDialog.open) permissionDialog.showModal();
        try {
            const data = await request(current.plan.permissions_url);
            if (active !== current || appState.user?.id !== user) { permissionDialog.close(); return; }
            const sectors = data.supports_sectors === false ? [] : (Array.isArray(data.sectors) ? data.sectors : (current.plan.sectors || []));
            const hasSectors = sectors.length > 0;
            const isSectorCreator = data.permission_scope === 'sector_creator';
            const allowedLevels = new Set(Array.isArray(data.allowed_levels) && data.allowed_levels.length
                ? data.allowed_levels : (isSectorCreator ? ['sector'] : ['add', 'sector', 'full']));
            const accounts = Array.isArray(data.users) ? data.users : [];
            const accountsById = new Map(accounts.map(account => [account.id, account]));
            const sectorsById = new Map(sectors.map(sector => [sector.id, sector]));
            const draftGrants = new Map();
            for (const account of accounts) {
                if (account.level === 'sector') {
                    if (hasSectors && sectorsById.has(account.sector_id)) {
                        draftGrants.set(account.id, {level: 'sector', sector_id: account.sector_id});
                    } else if (!isSectorCreator) {
                        draftGrants.set(account.id, {level: '__deleted_sector__', sector_id: ''});
                    }
                } else if (account.level && allowedLevels.has(account.level)) {
                    draftGrants.set(account.id, {level: account.level, sector_id: ''});
                }
            }

            const userField = document.createElement('label');
            userField.className = 'plan-permission-field';
            const userTitle = document.createElement('span');
            userTitle.textContent = 'Usuario';
            const userSelect = document.createElement('select');
            userSelect.className = 'form-select form-select-sm';
            userSelect.dataset.permissionUserSelect = 'true';
            userSelect.append(new Option('Selecciona un usuario…', ''));
            for (const account of accounts) {
                userSelect.append(new Option(permissionUserLabel(account), String(account.id)));
            }
            userSelect.disabled = !accounts.length;
            userField.append(userTitle, userSelect);

            const controls = document.createElement('div');
            controls.className = 'plan-permission-controls';
            controls.dataset.permissionControls = 'true';
            controls.hidden = true;

            const levelField = document.createElement('label');
            levelField.className = 'plan-permission-field';
            const levelTitle = document.createElement('span');
            levelTitle.textContent = 'Tipo de permiso de edición';
            const levelSelect = document.createElement('select');
            levelSelect.className = 'form-select form-select-sm';
            levelSelect.dataset.permissionLevelSelect = 'true';
            levelSelect.append(new Option('Sin permiso', ''));
            if (allowedLevels.has('add')) levelSelect.append(new Option('Solo agregar', 'add'));
            if (allowedLevels.has('sector')) {
                const sectorOption = new Option('Solo en sector', 'sector');
                sectorOption.disabled = !hasSectors;
                levelSelect.append(sectorOption);
            }
            if (allowedLevels.has('full')) levelSelect.append(new Option('Edición total', 'full'));
            levelField.append(levelTitle, levelSelect);

            const sectorField = document.createElement('label');
            sectorField.className = 'plan-permission-field plan-permission-sector-choice';
            const sectorTitle = document.createElement('span');
            sectorTitle.textContent = 'Sector permitido';
            const sectorSelect = document.createElement('select');
            sectorSelect.className = 'form-select form-select-sm';
            sectorSelect.dataset.permissionSectorSelect = 'true';
            for (const sector of sectors) {
                sectorSelect.append(new Option(current.kind === 'pdf' ? `${sector.name} · Pág. ${sector.page || 1}` : sector.name, sector.id));
            }
            sectorField.append(sectorTitle, sectorSelect);
            controls.append(levelField, sectorField);

            const summary = document.createElement('div');
            summary.className = 'plan-permission-summary';
            summary.dataset.permissionSummary = 'true';

            function levelDescription(entry) {
                if (entry.level === 'full') return 'Edición total';
                if (entry.level === 'add') return 'Solo agregar';
                if (entry.level === '__deleted_sector__') return 'Sector eliminado (sin acceso)';
                const sector = sectorsById.get(entry.sector_id);
                return sector ? `Solo en sector: ${sector.name}` : 'Solo en sector';
            }

            function renderSummary() {
                summary.replaceChildren();
                if (!draftGrants.size) return;
                const heading = document.createElement('p');
                heading.className = 'small text-muted mb-1';
                heading.textContent = isSectorCreator ? 'Permisos en tus sectores:' : 'Permisos asignados:';
                summary.append(heading);
                for (const [uid, entry] of draftGrants.entries()) {
                    const account = accountsById.get(uid);
                    if (!account) continue;
                    const chip = document.createElement('div');
                    chip.className = 'plan-permission-summary-item';
                    const selectBtn = document.createElement('button');
                    selectBtn.type = 'button';
                    selectBtn.className = 'btn btn-outline-secondary btn-sm text-start plan-permission-summary-pick';
                    selectBtn.textContent = `${permissionUserLabel(account)} · ${levelDescription(entry)}`;
                    selectBtn.onclick = () => {
                        userSelect.value = String(uid);
                        syncControlsFromUser();
                    };
                    const removeBtn = document.createElement('button');
                    removeBtn.type = 'button';
                    removeBtn.className = 'btn btn-outline-danger btn-sm';
                    removeBtn.setAttribute('aria-label', `Quitar permiso a ${permissionUserLabel(account)}`);
                    removeBtn.textContent = '×';
                    removeBtn.onclick = () => {
                        draftGrants.delete(uid);
                        if (Number(userSelect.value) === uid) syncControlsFromUser();
                        renderSummary();
                    };
                    chip.append(selectBtn, removeBtn);
                    summary.append(chip);
                }
            }

            function syncControlsFromUser() {
                if (!userSelect.value) {
                    controls.hidden = true;
                    return;
                }
                const uid = Number(userSelect.value);
                const entry = draftGrants.get(uid) || {level: '', sector_id: ''};
                controls.hidden = false;
                let orphanOption = levelSelect.querySelector('option[value="__deleted_sector__"]');
                if (entry.level === '__deleted_sector__') {
                    if (!orphanOption) {
                        orphanOption = new Option('Sector eliminado (sin acceso)', '__deleted_sector__');
                        levelSelect.append(orphanOption);
                    }
                } else {
                    orphanOption?.remove();
                }
                levelSelect.value = entry.level || '';
                const sectorMode = levelSelect.value === 'sector' && hasSectors;
                sectorField.hidden = !sectorMode;
                sectorSelect.disabled = !sectorMode;
                if (sectorMode) {
                    sectorSelect.value = sectorsById.has(entry.sector_id) ? entry.sector_id : sectors[0].id;
                }
            }

            function commitControlsToDraft() {
                if (!userSelect.value) return;
                const uid = Number(userSelect.value);
                const level = levelSelect.value;
                const sectorMode = level === 'sector' && hasSectors;
                sectorField.hidden = !sectorMode;
                sectorSelect.disabled = !sectorMode;
                if (!level) {
                    draftGrants.delete(uid);
                } else if (level === 'sector') {
                    if (!hasSectors) {
                        levelSelect.value = '';
                        draftGrants.delete(uid);
                    } else {
                        if (!sectorSelect.value && sectors.length) sectorSelect.value = sectors[0].id;
                        draftGrants.set(uid, {level: 'sector', sector_id: sectorSelect.value});
                    }
                } else {
                    draftGrants.set(uid, {level, sector_id: ''});
                }
                renderSummary();
            }

            userSelect.addEventListener('change', syncControlsFromUser);
            levelSelect.addEventListener('change', commitControlsToDraft);
            sectorSelect.addEventListener('change', commitControlsToDraft);
            list.append(userField, controls, summary);
            renderSummary();
            syncControlsFromUser();

            if (!accounts.length) {
                feedback.textContent = 'No hay trabajadores o administradores disponibles para asignar.';
            } else if (data.supports_sectors === false) {
                feedback.textContent = 'El servicio compartido aún no admite permisos por sector.';
            } else if (!hasSectors) {
                feedback.textContent = 'Para otorgar permiso de «Solo en sector», primero crea al menos un sector en el plano.';
            } else {
                feedback.textContent = '';
            }
            save.disabled = false;
            save.onclick = async () => {
                save.disabled = true; feedback.textContent = 'Aplicando permisos…';
                try {
                    const grants = Array.from(draftGrants.entries()).map(([uid, entry]) => {
                        const row = {user_id: uid, level: entry.level};
                        if (entry.level === 'sector') row.sector_id = entry.sector_id;
                        return row;
                    });
                    await post(current.plan.permissions_url, {grants});
                    permissionDialog.close(); status('Permisos de edición actualizados.');
                } catch (error) { feedback.textContent = error.message; }
                finally { save.disabled = false; }
            };
        } catch (error) { feedback.textContent = error.message; }
    }
    const uploadStages = { queued: 'Guardado en este dispositivo. Esperando turno para subir…', preparing: 'Preparando los archivos para la nube…',
        pdf: 'Subiendo el PDF a la nube…', excel: 'Subiendo el Excel y sus hojas a la nube…',
        database: 'Guardando el plano, las hojas y los botones en la base de datos…', confirming: 'Confirmando el guardado completo…' };
    const autoSaveBar = document.createElement('aside');
    autoSaveBar.id = 'autoSaveUploadBar';
    autoSaveBar.className = 'autosave-upload-bar';
    autoSaveBar.hidden = true;
    autoSaveBar.setAttribute('role', 'status');
    autoSaveBar.setAttribute('aria-live', 'polite');
    autoSaveBar.innerHTML = `<span class="autosave-upload-caret" aria-hidden="true"></span>
        <div class="autosave-upload-head"><span class="autosave-upload-label"></span><span class="autosave-upload-timer">0,0 s</span></div>
        <progress class="autosave-upload-progress" max="100" value="15"></progress>
        <small class="autosave-upload-detail"></small>`;
    document.body.append(autoSaveBar);
    const autoSaveLabel = autoSaveBar.querySelector('.autosave-upload-label');
    const autoSaveTimerEl = autoSaveBar.querySelector('.autosave-upload-timer');
    const autoSaveProgressEl = autoSaveBar.querySelector('.autosave-upload-progress');
    const autoSaveDetailEl = autoSaveBar.querySelector('.autosave-upload-detail');
    let autoSaveJobId = 0, autoSaveTickTimer = null, autoSaveHideTimer = null, autoSavePositionRaf = 0;
    let autoSaveAnchorSpec = null, autoSaveLastResult = null;
    const formatElapsed = (ms) => `${(Math.max(0, ms) / 1000).toFixed(1).replace('.', ',')} s`;
    function clearAutoSaveTimers() {
        clearInterval(autoSaveTickTimer); autoSaveTickTimer = null;
        clearTimeout(autoSaveHideTimer); autoSaveHideTimer = null;
    }
    function stopAutoSavePositionLoop() {
        cancelAnimationFrame(autoSavePositionRaf);
        autoSavePositionRaf = 0;
    }
    function isUsableAnchor(node) {
        if (!node || !node.isConnected) return false;
        const rect = node.getBoundingClientRect();
        if (rect.width <= 0 || rect.height <= 0) return false;
        const container = node.closest('#pdfViewport, #dxfViewport');
        if (container) {
            const box = container.getBoundingClientRect();
            if (rect.bottom < box.top || rect.top > box.bottom || rect.right < box.left || rect.left > box.right) return false;
        }
        return rect.bottom >= 0 && rect.top <= window.innerHeight && rect.right >= 0 && rect.left <= window.innerWidth;
    }
    function resolveAnchorCandidate(spec) {
        const value = typeof spec === 'function' ? spec(autoSaveLastResult) : spec;
        const el = typeof value === 'string' ? document.querySelector(value) : value;
        return isUsableAnchor(el) ? el : null;
    }
    function resolveAutoSaveAnchor() {
        const custom = resolveAnchorCandidate(autoSaveAnchorSpec);
        if (custom) return custom;
        const viewportPin = active?.viewport?.querySelector('.plan-pin-pending .motor-pin, .plan-pin-pending, .pdf-plan-marker.selected, .motor-target.selected .motor-pin, .motor-target.selected');
        if (isUsableAnchor(viewportPin)) return viewportPin;
        const fallbackBtn = full ? byId('fullscreenAddMarker') : byId(active?.kind === 'pdf' ? 'btnPdfAddMarker' : 'btnAddCadMarker');
        return isUsableAnchor(fallbackBtn) ? fallbackBtn : null;
    }
    function positionAutoSaveBar() {
        if (autoSaveBar.hidden) return;
        const vw = window.innerWidth || document.documentElement.clientWidth;
        const vh = window.innerHeight || document.documentElement.clientHeight;
        const barRect = autoSaveBar.getBoundingClientRect();
        const pad = 6, gap = 6;
        const anchor = resolveAutoSaveAnchor();
        if (!anchor) {
            autoSaveBar.dataset.placement = 'floating';
            autoSaveBar.style.left = `${Math.round(Math.max(pad, (vw - barRect.width) / 2))}px`;
            autoSaveBar.style.top = `${Math.round(Math.max(pad, Math.min(vh - barRect.height - pad, full ? 64 : vh * 0.16)))}px`;
            return;
        }
        const rect = anchor.getBoundingClientRect();
        const centerX = rect.left + rect.width / 2;
        const left = Math.round(Math.max(pad, Math.min(vw - barRect.width - pad, centerX - barRect.width / 2)));
        const caretX = Math.round(Math.max(16, Math.min(barRect.width - 16, centerX - left)));
        const belowTop = Math.round(rect.bottom + gap);
        const aboveTop = Math.round(rect.top - gap - barRect.height);
        let placement = 'below', top = belowTop;
        if (belowTop + barRect.height > vh - pad) {
            if (aboveTop >= pad) {
                placement = 'above';
                top = aboveTop;
            } else {
                top = Math.round(Math.max(pad, vh - barRect.height - pad));
            }
        }
        autoSaveBar.dataset.placement = placement;
        autoSaveBar.style.left = `${left}px`;
        autoSaveBar.style.top = `${top}px`;
        autoSaveBar.style.setProperty('--caret-x', `${caretX}px`);
    }
    function startAutoSavePositionLoop() {
        stopAutoSavePositionLoop();
        const step = () => {
            if (autoSaveBar.hidden) { autoSavePositionRaf = 0; return; }
            positionAutoSaveBar();
            autoSavePositionRaf = requestAnimationFrame(step);
        };
        autoSavePositionRaf = requestAnimationFrame(step);
    }
    function hideAutoSaveBar() {
        autoSaveJobId++;
        clearAutoSaveTimers();
        stopAutoSavePositionLoop();
        autoSaveAnchorSpec = null;
        autoSaveLastResult = null;
        autoSaveBar.hidden = true;
        delete autoSaveBar.dataset.state;
        delete autoSaveBar.dataset.placement;
    }
    function finishAutoSaveBar(jobId, state, { label, detail, progress = 100, elapsedMs, hideAfterMs = 2600 }) {
        if (autoSaveJobId !== jobId) return;
        clearAutoSaveTimers();
        const elapsed = formatElapsed(elapsedMs);
        autoSaveBar.dataset.state = state;
        autoSaveTimerEl.textContent = elapsed;
        autoSaveProgressEl.value = progress;
        if (label) autoSaveLabel.textContent = label;
        autoSaveDetailEl.textContent = detail ?? `${label} en ${elapsed}`;
        positionAutoSaveBar();
        autoSaveHideTimer = setTimeout(() => { if (autoSaveJobId === jobId) hideAutoSaveBar(); }, hideAfterMs);
    }
    function isRetryableCloudError(message) {
        return /sin conexión con la nube|no se pudo completar el envío|otra operación en curso|no se pudo conectar al servicio compartido|servidor temporalmente|reintentando subida|ya tiene otro contenido/i.test(String(message || ''));
    }
    async function awaitAutoSaveCloud(jobId, plan, targetRevision, startedAt, doneLabel) {
        const kind = plan.kind;
        const originalId = plan.original_plan_id || plan.id;
        const statusUrl = `/api/projects/?status=1&${encodeURIComponent(kind)}=${encodeURIComponent(originalId)}`;
        const deadline = Date.now() + 120_000;
        const pollDelays = [250, 400, 650, 950, 1300];
        const activePollDelays = window.planosNative ? [150, 200, 300, 400, 500] : pollDelays;
        let uploadedSince = 0, pollIndex = 0, errorGraceUntil = 0;
        while (autoSaveJobId === jobId && Date.now() < deadline) {
            const delayMs = activePollDelays[Math.min(pollIndex++, activePollDelays.length - 1)];
            await new Promise(resolve => setTimeout(resolve, delayMs));
            if (autoSaveJobId !== jobId || active?.plan?.auto_save !== true || absolute) return;
            try {
                const data = await request(statusUrl);
                if (autoSaveJobId !== jobId) return;
                const saved = (data.plans || []).find(item => item.kind === kind && item.plan_id === originalId);
                const avail = data.availability?.[kind];
                if (!saved) {
                    const liveRev = Number(avail?.live_revision || 0);
                    const liveArch = Number(avail?.live_archived_revision || 0);
                    const backupPending = liveRev > liveArch || (targetRevision && liveArch < targetRevision);
                    if (backupPending) {
                        autoSaveProgressEl.value = 25;
                        autoSaveDetailEl.textContent = 'Preparando archivos para la nube…';
                        continue;
                    }
                    if ((!targetRevision && performance.now() - startedAt > 1200) || (performance.now() - startedAt > 5000)) {
                        finishAutoSaveBar(jobId, 'done', { label: doneLabel, elapsedMs: performance.now() - startedAt });
                        return;
                    }
                    continue;
                }
                const archived = Number(saved.live_archived_revision || 0);
                if (targetRevision && archived < targetRevision) {
                    autoSaveProgressEl.value = 35;
                    autoSaveDetailEl.textContent = 'Preparando archivos para la nube…';
                    continue;
                }
                if (saved.cloud_status === 'error') {
                    if (isRetryableCloudError(saved.cloud_error) && (!errorGraceUntil || Date.now() < errorGraceUntil)) {
                        errorGraceUntil ||= Date.now() + 6500;
                        autoSaveProgressEl.value = Math.max(40, autoSaveProgressEl.value || 40);
                        autoSaveDetailEl.textContent = 'Reintentando conexión con la nube…';
                        continue;
                    }
                    const errMsg = saved.cloud_error || 'Error al subir a la nube.';
                    finishAutoSaveBar(jobId, 'error', {
                        detail: errMsg,
                        elapsedMs: performance.now() - startedAt,
                        hideAfterMs: 5000,
                    });
                    if (/cambió en la nube|cambió antes de iniciar la subida|otro usuario|conflicto|revisar los cambios/i.test(errMsg)) {
                        checkPlanConflicts(plan);
                    }
                    return;
                }
                errorGraceUntil = 0;
                if (saved.cloud_status === 'pending') {
                    autoSaveProgressEl.value = Math.max(40, Math.min(95, saved.cloud_progress || 45));
                    autoSaveDetailEl.textContent = uploadStages[saved.cloud_stage] || 'Subiendo a la nube…';
                    continue;
                }
                if (saved.cloud_status === 'uploaded' || saved.cloud_status === 'partial') {
                    uploadedSince ||= Date.now();
                    autoSaveProgressEl.value = 95;
                    autoSaveDetailEl.textContent = 'Confirmando registro en la nube…';
                    if (Date.now() - uploadedSince < 8000) continue;
                }
                finishAutoSaveBar(jobId, 'done', { label: doneLabel, elapsedMs: performance.now() - startedAt });
                return;
            } catch (_) {
                if (window.relOffline?.offline || !navigator.onLine) {
                    finishAutoSaveBar(jobId, 'offline', {
                        detail: 'Sin conexión · Guardado localmente',
                        elapsedMs: performance.now() - startedAt,
                        hideAfterMs: 4000,
                    });
                    return;
                }
            }
        }
        if (autoSaveJobId === jobId) {
            finishAutoSaveBar(jobId, 'error', {
                detail: 'La subida está tardando más de lo esperado. Seguirá reintentándose en segundo plano.',
                elapsedMs: performance.now() - startedAt,
                hideAfterMs: 6000,
            });
        }
    }
    async function trackAutoSaveUpload(plan, { label = 'Subiendo cambios a la nube…', doneLabel = 'Subido a la nube', anchor = null } = {}, task) {
        if (!plan || plan.auto_save !== true) return await task();
        const jobId = ++autoSaveJobId;
        clearAutoSaveTimers();
        autoSaveAnchorSpec = anchor;
        autoSaveLastResult = null;
        const startedAt = performance.now();
        let targetRevision = 0, wasOffline = false;
        const onLiveResponse = (event) => {
            if (event.detail?.offline) wasOffline = true;
            if (event.detail?.revision) targetRevision = Math.max(targetRevision, event.detail.revision);
        };
        window.addEventListener('live-operation-response', onLiveResponse);
        if (!absolute) {
            autoSaveBar.hidden = false;
            autoSaveBar.dataset.state = 'uploading';
            autoSaveLabel.textContent = label;
            autoSaveTimerEl.textContent = '0,0 s';
            autoSaveProgressEl.value = 15;
            autoSaveDetailEl.textContent = 'Enviando cambios…';
            positionAutoSaveBar();
            startAutoSavePositionLoop();
            autoSaveTickTimer = setInterval(() => {
                if (autoSaveJobId === jobId) autoSaveTimerEl.textContent = formatElapsed(performance.now() - startedAt);
            }, 100);
        }
        try {
            const result = await task();
            autoSaveLastResult = result;
            if (autoSaveJobId !== jobId) return result;
            positionAutoSaveBar();
            if (wasOffline || window.relOffline?.offline || !navigator.onLine) {
                finishAutoSaveBar(jobId, 'offline', {
                    detail: 'Sin conexión · Guardado localmente',
                    elapsedMs: performance.now() - startedAt,
                    hideAfterMs: 4000,
                });
                return result;
            }
            autoSaveProgressEl.value = 30;
            autoSaveDetailEl.textContent = 'Subiendo a la nube…';
            awaitAutoSaveCloud(jobId, plan, targetRevision, startedAt, doneLabel);
            return result;
        } catch (error) {
            finishAutoSaveBar(jobId, 'error', {
                detail: error?.message || 'Error al guardar.',
                elapsedMs: performance.now() - startedAt,
                hideAfterMs: 5500,
            });
            throw error;
        } finally {
            window.removeEventListener('live-operation-response', onLiveResponse);
        }
    }
    for (const [id, anchor] of [['pdfProjectUploadProgress', 'pdfProjectSaveStatus'], ['cadProjectUploadProgress', 'cadProjectSaveStatus'], ['fullscreenUploadProgress', 'fullscreenPlanStatus']]) {
        const element = document.createElement('section');
        element.id = id; element.className = 'project-upload-progress'; element.hidden = true;
        element.innerHTML = '<p class="upload-stage mb-1" role="status" aria-live="polite"></p><progress max="100" aria-label="Etapas del guardado en la nube"></progress><small class="upload-hint"></small>';
        byId(anchor).after(element);
    }
    function renderUploadProgress() {
        const plan = active?.plan, pending = saving || plan?.cloud_status === 'pending';
        for (const id of ['pdfProjectUploadProgress', 'cadProjectUploadProgress', 'fullscreenUploadProgress']) {
            const element = byId(id);
            element.hidden = !plan || plan.auto_save === true || (id === 'fullscreenUploadProgress' ? !full : id.startsWith('pdf') !== (active.kind === 'pdf')) ||
                (!saving && !plan._saveRequestError && !['pending', 'uploaded', 'synced', 'partial', 'error'].includes(plan.cloud_status));
            if (element.hidden) continue;
            const state = saving ? 'pending' : plan._saveRequestError ? 'error' : plan.cloud_status;
            const message = saving ? 'Guardando los cambios en este dispositivo…' : plan._cloudPollDelayed && pending ? 'Esperando conexión para confirmar la subida…' :
                state === 'pending' ? uploadStages[plan.cloud_stage] || cloudMessages.pending : state === 'synced' ? cloudMessages.synced :
                ['uploaded', 'partial'].includes(state) ? 'Archivos almacenados en la nube' : 'No se completó la subida.';
            const label = element.querySelector('.upload-stage');
            if (label.textContent !== message) label.textContent = message;
            element.dataset.state = state;
            const bar = element.querySelector('progress');
            if (saving) bar.removeAttribute('value');
            else bar.value = ['synced', 'uploaded', 'partial'].includes(state) ? 100 : Math.min(95, Math.max(0, plan.cloud_progress || 5));
            bar.setAttribute('aria-valuetext', message);
            element.querySelector('.upload-hint').textContent = pending ? 'La subida todavía no ha terminado.' : state === 'synced' ? '' : ['uploaded', 'partial'].includes(state) ? 'El registro en la base de datos se confirma automáticamente.' : plan._saveRequestError || plan.cloud_error || '';
        }
    }
    function applyCloudState(plan, saved) {
        for (const key of ['cloud_status', 'cloud_error', 'cloud_stage', 'cloud_progress']) plan[key] = saved[key];
        plan._cloudPollDelayed = false;
    }

    async function request(url, options = {}) {
        const headers = new Headers(options.headers || {});
        if (options.method && options.method !== 'GET') headers.set('X-CSRFToken', csrfToken());
        const response = await fetch(url, { credentials: 'same-origin', cache: 'no-store', ...options, headers });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            if (response.status === 401) window.appAuth?.expire();
            const error = new Error(data.error || 'No se pudo completar la operación del proyecto.');
            error.status = response.status;
            throw error;
        }
        return data;
    }
    const post = (url, values = {}) => request(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(values) });
    function status(message, error = false, kind = active?.kind) {
        const id = kind === 'pdf' ? 'pdfProjectSaveStatus' : 'cadProjectSaveStatus';
        byId(id).textContent = message;
        byId(id).classList.toggle('text-danger', error);
        byId('fullscreenPlanStatus').textContent = message;
        byId('fullscreenPlanStatus').classList.toggle('has-error', error);
    }
    function rights(kind = active?.kind, plan = null) { return plan?.permissions || (active && active.kind === kind ? active.plan.permissions : null) || {}; }
    function canMove() { return Boolean(rights()[active?.kind === 'pdf' ? 'can_change_pdf_plan' : 'can_change_plan']); }
    function canDelete(kind = active?.kind, plan = null) { return Boolean(rights(kind, plan)[kind === 'pdf' ? 'can_delete_pdf_plan' : 'can_delete_plan']); }
    function canDeleteMarker() { return Boolean(rights()[active?.kind === 'pdf' ? 'can_delete_pdf_marker' : 'can_delete_cad_marker']); }
    function isBusy() { return saving || deleting || Boolean(active?.isBusy?.()); }
    function syncUserDeletePermission(value) {
        if (typeof value !== 'boolean' || !appState.user?.permissions) return;
        const changed = appState.user.permissions.can_delete_pdf_plan !== value
            || appState.user.permissions.can_delete_plan !== value;
        appState.user.permissions.can_delete_plan = value;
        appState.user.permissions.can_delete_pdf_plan = value;
        if (changed && active?.plan?.permissions) {
            active.plan.permissions.can_delete_plan = value;
            active.plan.permissions.can_delete_pdf_plan = value;
            if (active.kind === 'pdf') window.pdfWorkflow?.permissionsChanged?.();
            update();
        }
    }
    function update() {
        window.planSectors?.render(active);
        window.planDisplay?.render(active, selectedActions);
        byId('cadProjectActions').hidden = !appState.currentPlan;
        for (const button of byId('savedPlansContainer').querySelectorAll('[data-delete-plan]')) button.disabled = isBusy();
        for (const [kind, prefix] of [['pdf', 'Pdf'], ['dxf', 'Cad']]) {
            const listing = active?.kind === kind ? active.plan.listing : null;
            const openListingBtn = byId(`btn${prefix}OpenListing`);
            if (active?.kind === kind && openListingBtn) openListingBtn.hidden = !listing;
            const copy = byId(`btn${prefix}CopyButton`);
            copy.hidden = rights(kind).can_copy_button !== true;
            copy.disabled = copy.hidden || !selectedActions || isBusy();
            byId(`btnDelete${prefix}Plan`).disabled = isBusy();
        }
        const editable = Boolean(rights().can_assign);
        byId('fullscreenAddMarker').hidden = !editable;
        fullMenu.querySelector('[data-project-action="export"]').hidden = rights().can_export === false;
        fullMenu.querySelector('[data-project-action="add"]').hidden = !editable;
        const savedMotorsBtn = fullMenu.querySelector('[data-project-action="saved-motors"]');
        if (savedMotorsBtn) savedMotorsBtn.hidden = !rights().can_change_plan;
        for (const prefix of ['Pdf', 'Cad']) {
            const kind = prefix === 'Pdf' ? 'pdf' : 'dxf';
            const assignListingBtn = byId(`btn${prefix}AssignListing`);
            if (assignListingBtn) assignListingBtn.hidden = !rights(kind).can_change_plan;
            byId(`btn${prefix}ExportProject`).hidden = rights(kind).can_export === false;
            byId(`btnDelete${prefix}Plan`).hidden = active?.kind !== kind || !canDelete(kind);
        }
        byId('fullscreenDeletePlan').hidden = !active || !canDelete();
        byId('fullscreenMoveMarkerQuick').hidden = !active || !canMove();
        byId('fullscreenPermissions').hidden = !rights().can_manage_plan_permissions;
        for (const [kind, prefix] of [['pdf', 'Pdf'], ['dxf', 'Cad']]) {
            byId(`btn${prefix}PlanPermissions`).hidden = !rights(kind).can_manage_plan_permissions;
        }
        renderSidebarActions();
        for (const id of ['fullscreenDeletePlan', 'fullscreenAddMarker', 'fullscreenMoveMarkerQuick']) {
            const el = byId(id);
            if (el) el.disabled = isBusy();
        }
        renderUploadProgress();
        if (!active) return;
        const saveState = saving ? 'Guardando…'
            : active.plan._saveRequestError ? 'Error de guardado'
            : active.plan.cloud_status === 'error' ? 'Error al subir a la nube'
            : active.plan.cloud_status === 'pending' ? 'Subiendo a la nube…'
            : active.plan.cloud_status === 'synced' ? 'Auto guardado · En la nube'
            : ['uploaded', 'partial'].includes(active.plan.cloud_status) ? 'Auto guardado · Confirmando registro…'
            : 'Auto guardado activo';
        const statusEl = byId(active.kind === 'pdf' ? 'pdfProjectSaveStatus' : 'cadProjectSaveStatus');
        if (statusEl && (saveState !== lastSaveState || !statusEl.textContent)) {
            statusEl.textContent = saveState;
            statusEl.classList.toggle('text-danger', Boolean(active.plan._saveRequestError || active.plan.cloud_status === 'error'));
            lastSaveState = saveState;
        }
        byId('fullscreenPlanName').textContent = `${active.plan.name} · ${active.kind.toUpperCase()}`;
        const owner = active.plan.owner_name || 'Sin información';
        byId(active.kind === 'pdf' ? 'pdfPlanOwner' : 'cadPlanOwner').textContent = owner;
        byId('fullscreenPlanOwner').textContent = owner;
        byId('fullscreenMoveMarker').hidden = !canMove();
        const pageSelect = byId('fullscreenPage');
        pageSelect.hidden = active.kind !== 'pdf';
        if (active.kind === 'pdf') {
            pageSelect.replaceChildren();
            for (let index = 1; index <= active.plan.pages.length; index++) pageSelect.append(new Option(`${index} / ${active.plan.pages.length}`, String(index)));
            pageSelect.value = String(active.viewer.pageNumber || 1);
        }
    }
    function activate(configuration) {
        const samePlan = active && active.kind === configuration.kind
            && (active.plan.original_plan_id || active.plan.id) === (configuration.plan.original_plan_id || configuration.plan.id);
        if (active && !samePlan) window.planExcel?.clearMinimizedDraft?.();
        if (!active || active.kind !== configuration.kind || active.plan.id !== configuration.plan.id) selection(null);
        if (full && !samePlan) exitFullscreen();
        configuration.plan.auto_save = true;
        active = configuration;
        mountButtonList(configuration);
        update();
        window.planExcel?.syncResumePill?.();
        if (!full) {
            status(active.plan.cloud_status === 'pending' ? 'Auto guardado · Subiendo a la nube…'
                : active.plan.cloud_status === 'synced' ? 'Auto guardado · En la nube'
                : 'Auto guardado activo');
        }
    }
    function deactivate(kind) {
        if (active?.kind !== kind) return;
        window.planExcel?.clearMinimizedDraft?.();
        hideAutoSaveBar();
        hidePlanConflict();
        exitFullscreen();
        active = null;
        lastSaveState = '';
        selection(null);
        update();
    }
    let checkingChanges = false;
    let cloudSyncing = false;
    let editEpoch = 0;
    let livePollTimer = null;
    let liveIdleCount = 0;
    function scheduleReceiveChanges(delayMs) {
        clearTimeout(livePollTimer);
        const defaultWait = window.planosNative
            ? (liveIdleCount >= 5 ? 2500 : liveIdleCount >= 2 ? 1800 : 1200)
            : (liveIdleCount >= 6 ? 4000 : liveIdleCount >= 3 ? 2500 : liveIdleCount >= 1 ? 1500 : 1200);
        const wait = delayMs ?? defaultWait;
        livePollTimer = setTimeout(() => {
            livePollTimer = null;
            receiveChanges();
        }, wait);
    }
    function dirty() {
        editEpoch++;
        liveIdleCount = 0;
        scheduleReceiveChanges(1200);
        if (!active) return;
        const plan = active.plan;
        plan.auto_save = true;
        plan._projectDirty = false;
        status('Auto guardado');
        update();
        clearTimeout(plan._keepTimer);
        plan._keepTimer = setTimeout(() => {
            if (active?.plan === plan && navigator.onLine && !plan._fromOfflineCache) keepOnDevice(plan);
        }, 1200);
    }
    function swapPlan(kind, plan) {
        if (kind === 'pdf') window.pdfWorkflow?.swapPlan?.(plan);
        else window.planWorkflow?.swapPlan?.(plan);
    }
    function applyLivePlan(current, dataPlan, revision = null) {
        if (!current || !dataPlan) return;
        const plan = current.plan;
        const field = plan.kind === 'pdf' ? 'markers' : 'motors';
        const existing = new Map((plan[field] || []).map(button => [button.id, button]));
        dataPlan.auto_save = true;
        dataPlan._fromOfflineCache = false;
        if (Array.isArray(dataPlan[field])) {
            dataPlan[field] = dataPlan[field].map(button => Object.assign(existing.get(button.id) || {}, button));
        }
        Object.assign(plan, dataPlan);
        if (revision != null) plan._liveRevision = revision;
        else if (dataPlan.live_revision) plan._liveRevision = dataPlan.live_revision;
        current.refresh?.();
        update();
        window.workbookEditor?.refreshLive?.(plan);
        window.buttonDetails?.refreshLive?.(plan);
        window.planVersions?.remember?.(plan);
        clearTimeout(plan._keepTimer);
        plan._keepTimer = setTimeout(() => {
            if (active?.plan === plan) keepOnDevice(plan);
        }, 1200);
    }
    async function receiveChanges({ showSlowBanner = false } = {}) {
        if (checkingChanges) return;
        checkingChanges = true;
        let slowBannerShown = false;
        let retrySoon = false;
        try {
            const current = active;
            const plan = current?.plan;
            if (!plan || plan.is_draft || document.hidden || !navigator.onLine) return;
            if (current.isBusy?.() || saving || deleting
                || window.relOffline?.liveSending || window.planSectors?.editing
                || current.viewer?.pointers?.size || (current.areaPanel && !current.areaPanel.hidden)) {
                retrySoon = true;
                return;
            }
            const epoch = editEpoch;
            const baseUrl = plan.live_changes_url || (`/api/projects/${plan.kind}/${plan.id}/changes/`);
            const known = plan._liveRevision ?? plan.live_revision ?? '';
            const response = await fetch(`${baseUrl}?since=${encodeURIComponent(known)}`, {
                cache: 'no-store', credentials: 'same-origin',
            });
            if (response.status === 404) {
                if (['pending', 'error'].includes(plan.cloud_status)
                        || window.relOffline?.liveSending || plan._fromOfflineCache) {
                    return;
                }
                if (active === current && active.plan === plan && !isBusy() && !window.relOffline?.syncing) {
                    const kind = plan.kind;
                    await removeMatchingDownloads(copy => matchesDevice({
                        kind,
                        plan_id: plan.original_plan_id || plan.id,
                        cloud_key: plan.cloud_key,
                        cloud_origin: plan.cloud_origin,
                    }, copy));
                    (kind === 'pdf' ? window.pdfWorkflow : window.planWorkflow).removeDeleted(plan.id, {
                        cloud_key: plan.cloud_key,
                        cloud_origin: plan.cloud_origin,
                    });
                    window.planExcel?.reset();
                    status('Este plano fue eliminado de la aplicación.', false, kind);
                }
                return;
            }
            if (!response.ok || response.status === 204) {
                if (response.status === 204) liveIdleCount = Math.min(liveIdleCount + 1, 10);
                return;
            }
            liveIdleCount = 0;
            if (showSlowBanner || window.appSignalMeter?.isSlow?.()) {
                slowBannerShown = true;
                showSlowCloudSync('Señal lenta: cargando plano de la nube…');
            }
            const data = await response.json().catch(() => null);
            if (!data?.plan) return;
            if (active?.plan !== plan || editEpoch !== epoch || current.isBusy?.() || saving || deleting
                || window.relOffline?.liveSending || window.planSectors?.editing
                || current.viewer?.pointers?.size || (current.areaPanel && !current.areaPanel.hidden)) {
                retrySoon = true;
                return;
            }
            applyLivePlan(current, data.plan, data.revision);
        } catch (_) {
            // Keep the current view while reconnecting.
            liveIdleCount = Math.min(liveIdleCount + 1, 10);
        } finally {
            checkingChanges = false;
            if (slowBannerShown) hideSlowCloudSync('Plano actualizado desde la nube.');
            scheduleReceiveChanges(retrySoon ? 600 : undefined);
        }
    }
    async function syncFromCloud({ reason = 'sync', checkDrive = true } = {}) {
        if (!appState.user || !navigator.onLine || cloudSyncing) return;
        cloudSyncing = true;
        const showingLibrary = byId('modalSavedPlans').classList.contains('show');
        if (showingLibrary && !libraryLoading) {
            listSaved({ quiet: true });
            showCloudProjects({ quiet: true });
        }
        const current = active;
        const plan = current?.plan;
        if (!plan || plan.is_draft || saving || deleting || current.isBusy?.() || window.planSectors?.editing
            || current.viewer?.pointers?.size || (current.areaPanel && !current.areaPanel.hidden)) {
            cloudSyncing = false;
            if (plan && !plan.is_draft) scheduleReceiveChanges(600);
            return;
        }
        const slow = Boolean(window.appSignalMeter?.isSlow?.());
        let bannerShown = false;
        let updated = false;
        const ensureBanner = () => {
            if (!bannerShown) {
                bannerShown = true;
                showSlowCloudSync('Señal lenta: cargando plano de la nube…');
            }
        };
        const slowTimer = slow && plan._fromOfflineCache ? null : setTimeout(() => { if (slow) ensureBanner(); }, 600);
        if (slow && plan._fromOfflineCache) ensureBanner();
        try {
            if (checkDrive && plan.version_url) {
                const url = new URL(plan.version_url, location.href);
                url.searchParams.set('version', plan.project_version || '');
                url.searchParams.set('live', '1');
                const info = await request(url);
                if (active !== current || active?.plan !== plan) return;
                if (info.has_conflict) {
                    showPlanConflict(plan, info);
                    return;
                }
                if (conflictState && (!plan.cloud_key || conflictState.cloudKey === plan.cloud_key)) {
                    hidePlanConflict();
                }
                const localRev = plan._liveRevision || plan.live_revision || '';
                const needsCloudRefresh = Boolean(info.remote);
                const needsDbRefresh = Boolean(
                    info.stale || plan._fromOfflineCache || (info.live_revision && info.live_revision !== localRev)
                );
                if (needsCloudRefresh || needsDbRefresh) {
                    if (slow || window.appSignalMeter?.isSlow?.()) ensureBanner();
                    const data = await request(
                        needsCloudRefresh ? info.refresh_url : (plan.published_detail_url || plan.detail_url),
                        needsCloudRefresh ? { method: 'POST' } : {},
                    );
                    if (active === current && active?.plan === plan) {
                        applyLivePlan(current, data.plan || data);
                        updated = true;
                        if (data.warning) checkPlanConflicts(active.plan);
                    }
                    return;
                }
            }
            await receiveChanges({ showSlowBanner: slow || reason === 'online' });
        } catch (_) {
            // Transient sync error during reconnect; next cycle retries cleanly.
        } finally {
            clearTimeout(slowTimer);
            cloudSyncing = false;
            if (bannerShown) hideSlowCloudSync(updated ? 'Plano actualizado desde la nube.' : '');
        }
    }
    scheduleReceiveChanges(1200);
    window.addEventListener('online', () => { liveIdleCount = 0; syncFromCloud({ reason: 'online', checkDrive: true }); });
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden) {
            liveIdleCount = 0;
            const now = Date.now();
            if (active?.plan && !active.plan.is_draft && navigator.onLine && now - resumeSyncLastAt >= 3000) {
                resumeSyncLastAt = now;
                syncFromCloud({ reason: 'resume', checkDrive: true });
            } else {
                scheduleReceiveChanges(150);
            }
        }
    });
    window.addEventListener('app-signal-changed', ({ detail }) => {
        if (detail.level > 0 && (detail.previous === 0 || detail.slow)) {
            syncFromCloud({ reason: 'signal', checkDrive: detail.previous === 0 });
        }
    });
    window.addEventListener('live-plan-synced', ({ detail }) => {
        const plan = active?.plan;
        if (!plan || plan.detail_url !== detail) return;
        editEpoch++;
        if (active) active.plan._liveRevision = null;
        status('Auto guardado');
        update();
        receiveChanges();
    });
    window.addEventListener('offline-project-synced', async ({ detail: { row, result, recovered } }) => {
        const current = active;
        listSaved({ quiet: true }).catch(() => {});
        if (row.kind === 'project') {
            byId('pdfStatus').textContent = `Plano «${row.name}» guardado en la base de datos.`;
            if (result?.plan_id) {
                request(`/api/pdf/plans/${result.plan_id}/`).then(published => {
                    window.planVersions?.remember?.(published);
                    keepOnDevice(published);
                }).catch(() => {});
            }
            return;
        }
        if (row.kind !== 'project-save') return;
        if (result?.plan_id) {
            const publishedUrl = `/api/${result.kind === 'pdf' ? 'pdf/' : ''}plans/${result.plan_id}/`;
            if (recovered && current?.plan.detail_url === row.detail) {
                try {
                    const published = await request(publishedUrl);
                    window.planVersions?.remember?.(published);
                    keepOnDevice(published);
                    if (active === current) {
                        await openPlan(result.kind, published, { versionChecked: true });
                        status('Plano guardado en la base de datos.');
                    }
                } catch (_) {
                    if (active === current) status('Plano guardado en la base de datos. Vuelve a abrirlo para cargarlo.');
                }
                return;
            }
            request(publishedUrl).then(published => {
                window.planVersions?.remember?.(published);
                keepOnDevice(published);
            }).catch(() => {});
        }
        if (current?.plan.detail_url !== row.detail) return;
        try {
            const plan = await request(row.detail);
            if (active !== current) return;
            Object.assign(current.plan, plan);
            current.plan.auto_save = true;
            current.plan._saveRequestError = '';
            current.plan._projectDirty = false;
            current.refresh?.();
            status('Plano guardado en la base de datos.');
            update();
        } catch (_) {
            if (active === current) status('Plano guardado en la base de datos. Vuelve a abrirlo para cargarlo.');
        }
    });
    const planExportBar = document.createElement('aside');
    planExportBar.id = 'planExportProgressBar';
    planExportBar.className = 'autosave-upload-bar plan-export-progress-bar';
    planExportBar.hidden = true;
    planExportBar.setAttribute('role', 'status');
    planExportBar.setAttribute('aria-live', 'polite');
    planExportBar.innerHTML = `<div class="autosave-upload-head"><span class="autosave-upload-label"></span><span class="autosave-upload-timer">0,0 s</span></div>
        <progress class="autosave-upload-progress" max="100" value="15"></progress>
        <small class="autosave-upload-detail"></small>`;
    document.body.append(planExportBar);
    const planExportLabel = planExportBar.querySelector('.autosave-upload-label');
    const planExportTimerEl = planExportBar.querySelector('.autosave-upload-timer');
    const planExportProgressEl = planExportBar.querySelector('.autosave-upload-progress');
    const planExportDetailEl = planExportBar.querySelector('.autosave-upload-detail');
    let exporting = false, exportJobId = 0, exportTickTimer = null, exportHideTimer = null;
    function clearExportTimers() {
        clearInterval(exportTickTimer); exportTickTimer = null;
        clearTimeout(exportHideTimer); exportHideTimer = null;
    }
    async function exportProjectWithProgress(url, planName = '') {
        if (!url || exporting) return;
        exporting = true;
        const jobId = ++exportJobId;
        clearExportTimers();
        const startedAt = performance.now();
        let pct = 15;
        planExportBar.hidden = false;
        planExportBar.dataset.state = 'uploading';
        planExportLabel.textContent = 'Actualizando .planproj…';
        planExportTimerEl.textContent = '0,0 s';
        planExportProgressEl.value = pct;
        planExportDetailEl.textContent = 'Empaquetando plano, botones y Excel…';
        exportTickTimer = setInterval(() => {
            if (exportJobId !== jobId) return;
            planExportTimerEl.textContent = formatElapsed(performance.now() - startedAt);
            if (pct < 88) {
                pct = Math.min(88, pct + (pct < 55 ? 7 : 3));
                planExportProgressEl.value = pct;
            }
        }, 100);
        const stem = String(planName || active?.plan?.name || 'proyecto')
            .replace(/\.[^.]+$/, '')
            .replace(/[\\/:*?"<>|]+/g, ' ')
            .replace(/\s+/g, ' ')
            .trim() || 'proyecto';
        const filename = `${stem}.planproj`;
        try {
            if (window.planosNative?.bridge) {
                await window.planosNative.bridge('export', {
                    url: new URL(url, location.href).href,
                    name: filename,
                    mime: 'application/zip',
                });
            } else {
                const response = await fetch(url, { credentials: 'same-origin', cache: 'no-store' });
                if (!response.ok) {
                    const data = await response.json().catch(() => ({}));
                    throw new Error(data.error || 'No se pudo generar el archivo .planproj.');
                }
                const contentType = String(response.headers?.get?.('content-type') || '');
                if (response.redirected || /text\/html/i.test(contentType)) {
                    throw new Error('Tu sesión expiró. Inicia sesión nuevamente para exportar el plano.');
                }
                if (contentType && !/(?:zip|octet-stream)/i.test(contentType)) {
                    throw new Error('La respuesta del servidor no corresponde a un archivo .planproj válido.');
                }
                const blob = await response.blob();
                const blobUrl = URL.createObjectURL(blob);
                const link = document.createElement('a');
                link.href = blobUrl;
                link.download = filename;
                document.body.append(link);
                link.click();
                link.remove();
                setTimeout(() => URL.revokeObjectURL(blobUrl), 5000);
            }
            if (exportJobId !== jobId) return;
            clearExportTimers();
            const elapsed = formatElapsed(performance.now() - startedAt);
            planExportBar.dataset.state = 'done';
            planExportLabel.textContent = '.planproj actualizado';
            planExportTimerEl.textContent = elapsed;
            planExportProgressEl.value = 100;
            planExportDetailEl.textContent = `Listo para guardar en ${elapsed}`;
            exportHideTimer = setTimeout(() => {
                if (exportJobId === jobId) {
                    planExportBar.hidden = true;
                    delete planExportBar.dataset.state;
                }
            }, 2600);
        } catch (error) {
            if (exportJobId !== jobId) return;
            clearExportTimers();
            const elapsed = formatElapsed(performance.now() - startedAt);
            planExportBar.dataset.state = 'error';
            planExportLabel.textContent = 'Error al exportar';
            planExportTimerEl.textContent = elapsed;
            planExportProgressEl.value = 100;
            planExportDetailEl.textContent = error?.message || 'No se pudo actualizar el .planproj.';
            status(error?.message || 'No se pudo actualizar el .planproj.', true);
            exportHideTimer = setTimeout(() => {
                if (exportJobId === jobId) {
                    planExportBar.hidden = true;
                    delete planExportBar.dataset.state;
                }
            }, 5000);
        } finally {
            exporting = false;
        }
    }
    function download(url) {
        const link = document.createElement('a');
        link.href = url;
        link.download = '';
        document.body.append(link);
        link.click();
        link.remove();
    }
    async function exportActive() {
        const current = active;
        if (!current || isBusy()) return;
        // Export builds/refreshes the .planproj on demand, never an implicit Guardar plano.
        await exportProjectWithProgress(current.plan.export_project_url, current.plan.name);
    }

    async function deletePlan(target = active) {
        if (!target || isBusy() || !canDelete(target.kind, target.plan)) return;
        const { kind, plan } = target;
        const isCloud = Boolean(plan.cloud_origin);
        const scopeLabel = isCloud
            ? 'Se eliminará permanentemente de la aplicación, de la base de datos y de Google Drive (sin quedar en la papelera) en todos los dispositivos.'
            : 'Se eliminará permanentemente este plano y sus botones de la aplicación y de la base de datos.';
        const duplicateWarning = hasDuplicateTitle(plan.name, plan.cloud_key, plan.cloud_origin);
        const confirmed = window.confirmPlanDeletion
            ? await window.confirmPlanDeletion({
                name: plan.name,
                date: plan.saved_at || plan.date,
                markerCount: Array.isArray(plan.markers) ? plan.markers.length : (plan.marker_count ?? null),
                cloudKey: plan.cloud_key,
                scopeLabel,
                duplicateWarning,
                actionLabel: 'Sí, eliminar este plano',
            })
            : await window.confirmAppAction('Eliminar plano',
                `¿Eliminar «${plan.name}» de la aplicación? Se quitarán sus botones y desaparecerá de Planos guardados.`,
                'Sí, eliminar este plano', { danger: true });
        if (!confirmed) return;
        if (isBusy() || !(await window.workbookEditor.requestClose())) return;
        deleting = true;
        libraryRequestVersion += 1;
        libraryLoading = false;
        update();
        try {
            const identity = { kind, plan_id: plan.id, cloud_key: plan.cloud_key || '', cloud_origin: plan.cloud_origin || '' };
            try { await post(plan.delete_url, { cloud_key: identity.cloud_key, expected_name: plan.name || '' }); }
            catch (error) { if (error.status !== 404) throw error; }
            cloudRows = cloudRows.filter(item => !matchesDevice(identity, { ...item, kind: 'pdf', plan_id: null, cloud_origin: item.id }));
            writeCachedCloudRows(appState.user?.id, cloudRows);
            await removeMatchingDownloads(copy => matchesDevice(identity, copy));
            libraryRequestVersion += 1;
            libraryLoading = false;
            if (kind === 'pdf') window.pdfWorkflow.removeDeleted(plan.id, { cloud_key: identity.cloud_key, cloud_origin: identity.cloud_origin });
            else window.planWorkflow.removeDeleted(plan.id);
            window.relOffline?.notifyCatalogChanged?.({
                action: 'deleted',
                cloud_key: identity.cloud_key,
                cloud_origin: identity.cloud_origin,
            });
            await listSaved();
            status('Plano eliminado', false, kind);
        } catch (error) {
            status(error.message, true, kind);
            byId('savedPlansFeedback').textContent = error.message;
        }
        finally { deleting = false; update(); }
    }

    function setMenu(open) {
        fullMenu.hidden = !open;
        byId('btnPlanFullscreenMenu').setAttribute('aria-expanded', String(open));
    }

    function mountButtonList({kind, viewport}) {
        if (viewport.parentElement.classList.contains('plan-view-frame')) return;
        const list = byId(kind === 'pdf' ? 'pdfMarkerList' : 'motorList');
        const filters = kind === 'pdf' ? byId('pdfMarkerFilters') : null;
        const frame = document.createElement('div');
        frame.className = 'plan-view-frame';
        const sidebar = document.createElement('aside');
        sidebar.className = 'plan-button-sidebar';
        sidebar.setAttribute('aria-label', 'Botones del plano');
        sidebar.innerHTML = `<div class="plan-button-sidebar-content">
            <div class="plan-button-sidebar-header">
                <button type="button" class="plan-button-list-toggle" aria-expanded="true">⋮</button>
                <strong>Botones</strong>
            </div>
            <div class="plan-button-sidebar-actions">
                <button type="button" class="plan-button-sidebar-action" data-button-action="assign" aria-label="Opciones del botón" title="Opciones del botón" aria-haspopup="dialog" hidden><i class="bi bi-gear" aria-hidden="true"></i></button>
                <button type="button" class="plan-button-sidebar-action" data-button-action="remove" aria-label="Eliminar botón" title="Eliminar botón" aria-haspopup="dialog" hidden><i class="bi bi-trash" aria-hidden="true"></i></button>
            </div>
        </div>`;
        const toggle = sidebar.querySelector('.plan-button-list-toggle');
        const heading = sidebar.querySelector('strong');
        toggle.setAttribute('aria-controls', list.id);
        function collapse(collapsed) {
            sidebar.classList.toggle('is-collapsed', collapsed);
            list.hidden = heading.hidden = collapsed;
            if (filters) filters.hidden = collapsed;
            toggle.setAttribute('aria-expanded', String(!collapsed));
            toggle.setAttribute('aria-label', collapsed ? 'Mostrar listado de botones' : 'Minimizar listado de botones');
            toggle.title = toggle.getAttribute('aria-label');
        }
        toggle.onclick = () => collapse(!list.hidden);
        for (const button of sidebar.querySelectorAll('[data-button-action]')) {
            button.onclick = () => selectedActions?.[button.dataset.buttonAction]?.();
        }
        collapse(false);
        if (filters) sidebar.firstElementChild.append(filters);
        sidebar.firstElementChild.append(list);
        viewport.before(frame);
        frame.append(sidebar, viewport);
    }

    function renderSidebarActions() {
        const sidebar = active?.viewport.closest('.plan-view-frame')?.querySelector('.plan-button-sidebar');
        if (!sidebar) return;
        const busy = isBusy();
        for (const [action, allowed] of [['assign', rights().can_change_plan], ['remove', canDeleteMarker()]]) {
            const button = sidebar.querySelector(`[data-button-action="${action}"]`);
            const available = Boolean(selectedActions?.[action]);
            button.hidden = !allowed || !available;
            button.disabled = busy;
        }
    }

    async function enterFullscreen() {
        if (!active || full) return;
        resetOutsideClicks();
        full = true;
        originalViewport = active.viewport.parentElement;
        placeholder = document.createComment('plan-viewport');
        originalViewport.before(placeholder);
        byId('fullscreenPlanViewport').append(originalViewport);
        if (active.areaPanel) byId('fullscreenPlanViewport').before(active.areaPanel);
        previousOverflow = document.body.style.overflow;
        document.body.style.overflow = 'hidden';
        overlay.hidden = false;
        update();
        try {
            // The app already fills its WebView. Android's document picker can
            // end DOM fullscreen while returning the file to that same workspace.
            if (!window.planosNative && document.documentElement.requestFullscreen && !document.fullscreenElement) {
                await document.documentElement.requestFullscreen();
                fullscreenOwned = true;
            }
        } catch (_) { /* The full-window workspace also works without this API. */ }
        active?.viewer.fit();
        byId('btnPlanFullscreenMenu').focus();
    }
    function exitFullscreen() {
        if (!full) return;
        leaveAbsolute(false);
        resetOutsideClicks();
        full = false;
        setMenu(false);
        if (placeholder?.parentNode && originalViewport) {
            const areaPanel = overlay.querySelector('#pdfAreaPanel');
            if (areaPanel) placeholder.before(areaPanel);
            placeholder.replaceWith(originalViewport);
        }
        placeholder = originalViewport = null;
        overlay.hidden = true;
        if (window.workbookEditor?.visible) {
            window.workbookEditor.previousBodyOverflow = previousOverflow;
            document.body.style.overflow = 'hidden';
        } else document.body.style.overflow = previousOverflow;
        if (fullscreenOwned && document.fullscreenElement) document.exitFullscreen().catch(() => {});
        fullscreenOwned = false;
        active?.viewer.fit();
        window.planDisplay?.render(active, selectedActions);
    }
    function showAbsoluteBack() {
        if (!absolute) return;
        byId('absoluteBack').classList.remove('is-idle');
        clearTimeout(absoluteTimer);
        absoluteTimer = setTimeout(() => {
            if (absolute && !window.workbookEditor?.visible) byId('absoluteBack').classList.add('is-idle');
        }, 5000);
    }
    async function enterAbsolute() {
        if (!full || !active || isBusy() || window.planSectors?.editing) return;
        hideAutoSaveBar();
        await active.setMode('explore');
        window.planSectors?.leaveSelection();
        absolute = true;
        setMenu(false);
        overlay.classList.add('plan-absolute');
        byId('absoluteBack').hidden = false;
        active.viewport.style.setProperty('--plan-annotation-opacity', '1');
        active.viewport.classList.remove('plan-annotations-hidden');
        active.viewer.fit();
        showAbsoluteBack();
        window.planExcel?.syncResumePill?.();
    }
    function leaveAbsolute(fit = true) {
        absolute = false;
        clearTimeout(absoluteTimer);
        overlay.classList.remove('plan-absolute');
        byId('absoluteBack').hidden = true;
        if (fit) {
            active?.viewer.fit();
            window.planDisplay?.render(active, selectedActions);
            byId('fullscreenAbsolute').focus();
        }
        window.planExcel?.syncResumePill?.();
    }
    byId('absoluteBack').onclick = () => leaveAbsolute();
    document.addEventListener('pointermove', showAbsoluteBack, {passive: true});
    document.addEventListener('pointerdown', showAbsoluteBack, {passive: true});
    document.addEventListener('keydown', showAbsoluteBack);

    async function preparePlan(plan) {
        if (!plan) return plan;
        const localSource = plan._localSourceFile;
        plan.auto_save = true;
        if (plan.is_draft) {
            plan = await request(plan.published_detail_url || `/api/${plan.kind === 'pdf' ? 'pdf/' : ''}plans/${plan.original_plan_id}/`);
            plan.auto_save = true;
        }
        if (localSource) plan._localSourceFile = localSource;
        return plan;
    }
    function selection(configuration) {
        if (selectedActions?.buttonId !== configuration?.buttonId) resetOutsideClicks();
        selectedActions = configuration;
        if (active) {
            const copy = byId(active.kind === 'pdf' ? 'btnPdfCopyButton' : 'btnCadCopyButton');
            copy.disabled = copy.hidden || !configuration || isBusy();
        }
        window.pieceLibrary?.setTarget(configuration?.target || null);
        window.planDisplay?.render(active, configuration);
        renderSidebarActions();
        byId('fullscreenSelection').hidden = !configuration;
        if (!configuration) return;
        byId('fullscreenSelectionName').textContent = configuration.name;
        byId('fullscreenAdjustArea').hidden = !configuration.adjustArea;
        byId('fullscreenAdjustArea').onclick = configuration.adjustArea;
    }

    const outsideClickInterval = 500;
    const clickMovementLimit = 6;
    let outsidePress = null, lastOutsideClick = null, pendingDeselection = null;
    const isMoveMode = () => Boolean(active?.viewer?.moving);
    function canActOutsideAt(target) {
        if (!active || (!selectedActions && !isMoveMode()) || !(target instanceof Element)) return false;
        if (target.closest('[data-pdf-marker-id], [data-motor-id]')) return false;
        if (active.viewport.contains(target) &&
            (active.viewer.placing || window.planSectors?.editing || target.closest('.sector-selectable, [data-sector-handle]'))) return false;
        // Keep controls that operate on the current button usable while editing.
        if (window.workbookEditor?.visible || document.querySelector('.modal.show, .app-confirm[open]') || !byId('pdfMarkerDialog').hidden) return false;
        return !(target.closest('button, input, select, textarea, label, a') && target.closest(
            '#btnPlanFullscreenMenu, #fullscreenPlanMenu, #fullscreenSelection, #pdfAreaPanel, .plan-sector-legend, .plan-button-sidebar, #btnPdfAdjustArea, #btnPdfMoveMarker, #btnMoveCadMarker, #fullscreenMoveMarkerQuick, #btnPdfCopyButton, #btnCadCopyButton'
        ));
    }
    function resetOutsideClicks() {
        outsidePress = lastOutsideClick = pendingDeselection = null;
    }
    function movedFromPress(event, press) {
        const limit = press.type === 'touch' ? 12 : clickMovementLimit;
        return Math.hypot(event.clientX - press.x, event.clientY - press.y) > limit;
    }
    function finishOutsideDeselection(press) {
        if (!press || pendingDeselection !== press) return;
        pendingDeselection = null;
        if (press.plan !== active?.plan || press.buttonId !== selectedActions?.buttonId) return;
        const workflow = active.kind === 'pdf' ? window.pdfWorkflow : window.planWorkflow;
        workflow?.deselect();
    }
    document.addEventListener('pointerdown', event => {
        pendingDeselection = null;
        if (event.button !== 0 || !event.isPrimary || !canActOutsideAt(event.target)) {
            resetOutsideClicks();
            return;
        }
        outsidePress = {id: event.pointerId, x: event.clientX, y: event.clientY,
            plan: active.plan, buttonId: selectedActions?.buttonId ?? null, moving: isMoveMode(), type: event.pointerType};
    }, true);
    document.addEventListener('pointermove', event => {
        if (outsidePress?.id === event.pointerId && movedFromPress(event, outsidePress)) resetOutsideClicks();
    }, true);
    document.addEventListener('pointerup', event => {
        const press = outsidePress;
        if (!press || press.id !== event.pointerId) return;
        outsidePress = null;
        const target = document.elementFromPoint(event.clientX, event.clientY);
        const movingNow = isMoveMode();
        if (movedFromPress(event, press) || press.plan !== active?.plan || press.moving !== movingNow ||
            (!press.moving && press.buttonId !== selectedActions?.buttonId) || !canActOutsideAt(target)) {
            resetOutsideClicks();
            return;
        }
        const now = performance.now();
        if (lastOutsideClick?.plan === press.plan && lastOutsideClick.moving === press.moving &&
            (press.moving || lastOutsideClick.buttonId === press.buttonId) &&
            lastOutsideClick.type === press.type && now - lastOutsideClick.time <= outsideClickInterval) {
            resetOutsideClicks();
            if (press.moving) {
                active.setMode('explore');
                return;
            }
            pendingDeselection = press;
            // Let the tap finish before removing controls that can shift the view.
            setTimeout(() => finishOutsideDeselection(press), 350);
        } else {
            lastOutsideClick = {...press, time: now};
        }
    }, true);
    document.addEventListener('click', () => finishOutsideDeselection(pendingDeselection));
    document.addEventListener('pointercancel', resetOutsideClicks, true);
    document.addEventListener('wheel', resetOutsideClicks, {capture: true, passive: true});
    for (const id of ['btnPdfCopyButton', 'btnCadCopyButton']) byId(id).onclick = () => window.planExcel?.copySelectedButton();

    async function openListing() { await window.planExcel?.openListings(); }
    async function configureListing() { await window.planExcel?.listings(); }

    async function isOpenPlanProtectedFromDeletion(plan) {
        if (!plan) return false;
        if (['pending', 'error'].includes(plan.cloud_status)) return true;
        if (Boolean(plan._projectDirty)) return true;
        if (Boolean(plan._fromOfflineCache)) return true;
        if (Boolean(window.relOffline?.liveSending)) return true;
        const offlineState = await window.relOffline?.state?.().catch(() => null);
        const rows = Array.isArray(offlineState?.rows) ? offlineState.rows : [];
        const planKey = plan.cloud_key || '';
        const planId = plan.original_plan_id || plan.id;
        return rows.some(row => {
            if (!row || typeof row !== 'object' || row.state === 'done') return false;
            const rowKey = row.cloud_key || row.entity || '';
            if (planKey && rowKey && (rowKey === planKey || rowKey.endsWith('/' + planKey))) return true;
            const rowPlanId = row.original_plan_id ?? row.plan_id;
            if (planId != null && rowPlanId != null && String(rowPlanId) === String(planId)) return true;
            if (plan.detail_url && (row.detail === plan.detail_url || row.projectDetail === plan.detail_url || row.detail_url === plan.detail_url)) return true;
            return false;
        });
    }

    async function listSaved({ quiet = false, statusOnly = false } = {}) {
        const userId = appState.user?.id;
        if (!userId) return;
        const version = ++libraryRequestVersion;
        const parameters = new URLSearchParams();
        if (ownHistory) parameters.set('mine', '1');
        if (statusOnly) parameters.set('status', '1');
        for (const [kind, workflow] of [['pdf', window.pdfWorkflow], ['dxf', window.planWorkflow]]) {
            if (workflow?.currentPlan) parameters.set(kind, workflow.currentPlan.original_plan_id || workflow.currentPlan.id);
        }
        const container = byId('savedPlansContainer');
        if (!quiet) {
            byId('savedPlansFeedback').textContent = '';
            librarySignature = null;
            if (!localRows.length && !cloudRows.length) container.textContent = 'Cargando planos guardados…';
        }
        libraryLoading = true;
        try {
            const data = await request(`/api/projects/?${parameters}`);
            if (version !== libraryRequestVersion || appState.user?.id !== userId) return;
            if (typeof data.cloud_mode === 'boolean') serverCloudMode = data.cloud_mode;
            if (!statusOnly && typeof data.can_delete_plans === 'boolean') {
                syncUserDeletePermission(data.can_delete_plans);
            }
            const missing = Object.entries(data.availability || {}).filter(([, state]) => state.exists === false);
            if (missing.length && !isBusy() && !window.relOffline?.syncing) {
                for (const [kind, state] of missing) {
                    const workflow = kind === 'pdf' ? window.pdfWorkflow : window.planWorkflow;
                    const currentPlan = workflow?.currentPlan;
                    if (!currentPlan || (currentPlan.original_plan_id || currentPlan.id) !== state.id) continue;
                    if ((!currentPlan.saved_at && !currentPlan.cloud_origin)
                        || (await isOpenPlanProtectedFromDeletion(currentPlan))) continue;
                    workflow.removeDeleted(state.id, {
                        cloud_key: currentPlan.cloud_key,
                        cloud_origin: currentPlan.cloud_origin,
                    });
                    window.planExcel?.reset();
                    status('Este plano fue eliminado de la aplicación.', false, kind);
                }
            }
            if (!statusOnly && (ownHistory || cloudLoaded || (cloudFailed && serverCloudMode === false))) {
                byId('savedCountBadge').textContent = ownHistory ? data.plans.length : libraryRows().length;
            }
            const currentSaved = data.plans.find(saved => saved.kind === active?.kind && saved.plan_id === (active?.plan.original_plan_id || active?.plan.id));
            if (currentSaved && !saving && (!active.plan.saved_at || Date.parse(currentSaved.date) >= Date.parse(active.plan.saved_at))) {
                const current = active;
                const fullEditChanged = current.plan.permissions?.can_change_plan !== currentSaved.permissions?.can_change_plan;
                const sectorScopeChanged = current.plan.permissions?.allowed_sector_id !== currentSaved.permissions?.allowed_sector_id
                    || current.plan.permissions?.can_create_sectors !== currentSaved.permissions?.can_create_sectors;
                if (currentSaved.permissions && !current.plan.workbook_error) {
                    if (typeof currentSaved.permissions.can_delete_pdf_plan === 'boolean') {
                        syncUserDeletePermission(currentSaved.permissions.can_delete_pdf_plan);
                    }
                    current.plan.permissions = {...currentSaved.permissions};
                    if (fullEditChanged || sectorScopeChanged) {
                        for (const button of current.plan.markers || current.plan.motors) {
                            button.can_edit = current.plan.permissions.can_change_plan;
                        }
                        current.refresh?.();
                    }
                }
                const previousCloudStatus = active.plan.cloud_status;
                if (!active.plan.saved_at || Date.parse(currentSaved.date) > Date.parse(active.plan.saved_at)) active.plan._saveRequestError = '';
                active.plan.saved_at = currentSaved.date;
                applyCloudState(active.plan, currentSaved);
                if (previousCloudStatus !== 'synced' && currentSaved.cloud_status === 'synced') {
                    window.relOffline?.notifyCatalogChanged?.({
                        action: 'synced',
                        cloud_key: currentSaved.cloud_key || active.plan.cloud_key || '',
                        cloud_origin: currentSaved.cloud_origin || active.plan.cloud_origin || '',
                    });
                }
                update();
            }
            if (statusOnly || (quiet && !byId('modalSavedPlans').classList.contains('show'))) return;
            localRows = [...data.plans, ...(data.cached || [])];
            renderLibrary();
        } catch (error) {
            // Connection failures never mean a plan was deleted. Keep the last
            // confirmed state until this installation can be reached again.
            if (version === libraryRequestVersion && appState.user?.id === userId && !quiet) {
                container.textContent = error.message;
            }
            if (active?.plan.cloud_status === 'pending') { active.plan._cloudPollDelayed = true; renderUploadProgress(); }
        } finally { if (version === libraryRequestVersion) libraryLoading = false; }
    }
    const titleKey = (name) => String(name || '').replace(/\.pdf$/i, '').trim().toLocaleLowerCase('es');
    const matchesDevice = (copy, device) => {
        if (window.relOffline?.samePlanIdentity) return window.relOffline.samePlanIdentity(copy, device);
        if (!copy || !device) return false;
        if (copy.kind && device.kind && copy.kind !== device.kind) return false;
        if (copy.cloud_key && device.cloud_key) return copy.cloud_key === device.cloud_key;
        if (copy.cloud_origin && device.cloud_origin) return copy.cloud_origin === device.cloud_origin;
        if (copy.cloud_key || copy.cloud_origin || device.cloud_key || device.cloud_origin) return false;
        return copy.plan_id != null && device.plan_id != null && copy.plan_id === device.plan_id;
    };
    function hasDuplicateTitle(name, excludeKey = '', excludeOrigin = '') {
        const target = titleKey(name);
        if (!target) return false;
        const candidates = [
            ...cloudRows.map(c => ({ name: c.title || c.name, cloud_key: c.cloud_key || '', cloud_origin: c.id || '' })),
            ...localRows.map(l => ({ name: l.name, cloud_key: l.cloud_key || '', cloud_origin: l.cloud_origin || '' })),
        ];
        const distinct = new Set();
        for (const item of candidates) {
            if (titleKey(item.name) !== target) continue;
            if ((excludeKey && item.cloud_key === excludeKey) || (excludeOrigin && item.cloud_origin === excludeOrigin)) continue;
            distinct.add(item.cloud_key || item.cloud_origin || item.name);
        }
        return distinct.size > 0;
    }
    const cloudCacheKey = (userId) => userId ? `reloncavi.cloudRows.${userId}` : '';
    const CLOUD_CACHE_TTL_MS = 30 * 1000;
    function readCachedCloudRows(userId) {
        const key = cloudCacheKey(userId);
        if (!key) return null;
        try {
            const parsed = JSON.parse(sessionStorage.getItem(key) || 'null');
            if (!parsed || !Array.isArray(parsed.plans)) return null;
            if (Date.now() - Number(parsed.at || 0) > CLOUD_CACHE_TTL_MS) return null;
            return parsed.plans;
        } catch (_) { return null; }
    }
    function writeCachedCloudRows(userId, plans) {
        const key = cloudCacheKey(userId);
        if (!key) return;
        try { sessionStorage.setItem(key, JSON.stringify({ at: Date.now(), plans })); } catch (_) {}
    }
    function libraryRows() {
        const entries = [];
        const seenCloudKeys = new Set();
        const seenCloudIds = new Set();
        for (const cloud of cloudRows) {
            const key = cloud.cloud_key || '';
            if ((cloud.id && seenCloudIds.has(cloud.id)) || (key && seenCloudKeys.has(key))) continue;
            if (cloud.id) seenCloudIds.add(cloud.id);
            if (key) seenCloudKeys.add(key);
            entries.push({ name: cloud.title || cloud.name, cloud, copies: [] });
        }
        const sameLocal = (a, b) => {
            if (a.kind && b.kind && a.kind !== b.kind) return false;
            if (a.cloud_key && b.cloud_key) return a.cloud_key === b.cloud_key;
            if (a.cloud_origin && b.cloud_origin) return a.cloud_origin === b.cloud_origin;
            if (a.cloud_key || a.cloud_origin || b.cloud_key || b.cloud_origin) return false;
            return a.plan_id != null && b.plan_id != null && a.plan_id === b.plan_id;
        };
        const uploadingStatus = (item) =>
            ['pending', 'uploaded', 'partial'].includes(item?.cloud_status)
            || (item?.cloud_status === 'error' && !item?.cloud_origin);
        for (const copy of localRows) {
            const match = entries.find(({ cloud, copies }) =>
                copies.some(local => sameLocal(local, copy)) ||
                (cloud && copy.kind === 'pdf' && (
                    (copy.cloud_origin && copy.cloud_origin === cloud.id) ||
                    (cloud.cloud_key && copy.cloud_key === cloud.cloud_key)
                ))
            );
            if (match) {
                if (!match.copies.some(local => local.kind === copy.kind && local.plan_id != null && local.plan_id === copy.plan_id)) {
                    match.copies.push(copy);
                }
            } else {
                if (!ownHistory && !uploadingStatus(copy)) {
                    if (cloudLoaded || !cloudFailed || serverCloudMode !== false) continue;
                }
                entries.push({ name: copy.name, cloud: null, copies: [copy] });
            }
        }
        const order = byId('savedCloudOrder')?.value || 'newest';
        const day = byId('savedCloudDate')?.value || '';
        const localDate = new Intl.DateTimeFormat('sv-SE', { year: 'numeric', month: '2-digit', day: '2-digit' });
        const date = entry => Date.parse(entry.cloud?.date || entry.copies[0]?.date || '') || 0;
        return entries.filter(entry => {
            if (!day) return true;
            const rawDate = entry.cloud?.date || entry.copies[0]?.date;
            return Boolean(rawDate && Number.isFinite(Date.parse(rawDate)) && localDate.format(new Date(rawDate)) === day);
        }).sort((a, b) => (order === 'oldest' ? date(a) - date(b) : date(b) - date(a)));
    }
    function libraryAction(label, icon, style, callback) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = `btn btn-sm btn-outline-${style}`;
        button.title = label;
        button.setAttribute('aria-label', label);
        button.innerHTML = `<i class="bi ${icon}" aria-hidden="true"></i>`;
        button.addEventListener('click', callback);
        return button;
    }
    function renderLibrary() {
        const offline = Boolean(window.relOffline?.offline || !navigator.onLine);
        const container = byId('savedPlansContainer');
        if (offline) {
            librarySignature = 'offline';
            container.replaceChildren();
            container.textContent = 'Sin conexión con la nube. Conéctate para ver los planos guardados en la nube.';
            update();
            return;
        }
        const rows = libraryRows();
        const awaitingCloud = !ownHistory && !cloudLoaded && !cloudFailed;
        const cloudErrorWithoutRows = !ownHistory && cloudFailed && serverCloudMode !== false && !rows.length;
        const signature = JSON.stringify([rows, offline, awaitingCloud, cloudErrorWithoutRows, Boolean(appState.user?.permissions?.can_delete_pdf_plan)]);
        if (signature === librarySignature) return;
        librarySignature = signature;
        container.replaceChildren();
        if (!rows.length) {
            container.textContent = awaitingCloud
                ? 'Cargando planos guardados…'
                : cloudErrorWithoutRows
                    ? 'No se pudo consultar la lista de la nube. Pulsa «Actualizar lista» para reintentar.'
                    : 'No hay planos para mostrar con estos filtros.';
        }
        for (const entry of rows) {
            const { copies, cloud, name } = entry;
            const local = copies[0];
            const kind = local?.kind || 'pdf';
            const row = document.createElement('div');
            row.className = 'list-group-item saved-plan-row rounded-3';
            const open = document.createElement('button');
            open.type = 'button';
            open.className = 'btn text-start flex-grow-1 text-break';
            const title = document.createElement('span');
            title.textContent = name;
            const badge = document.createElement('small');
            badge.className = 'project-kind-badge';
            badge.textContent = [
                kind.toUpperCase(),
                local?.auto_save && 'Auto guardado',
                local?.cloud_status === 'error' ? (local?.cloud_error ? `Error al subir: ${local.cloud_error}` : 'Error al subir · Pendiente en este equipo')
                    : local?.cloud_status === 'pending' ? 'Subiendo a la nube…'
                    : (cloud || local?.cloud_origin || local?.cloud_status === 'synced') && 'En la nube',
                local?.cloud_status === 'partial' && 'Confirmando registro en la nube',
                local?.cloud_status === 'uploaded' && 'Archivos en la nube · Confirmando registro',
                (cloud?.date || local?.date) && new Date(cloud?.date || local.date).toLocaleString('es-CL'),
            ].filter(Boolean).join(' · ');
            if (local?.cloud_status === 'error' && local?.cloud_error) badge.title = local.cloud_error;
            open.append(title, badge);
            open.addEventListener('click', () => openLibraryEntry(entry));
            row.append(open);
            if (local?.export_url && local.permissions?.can_export !== false) {
                row.append(libraryAction('Exportar proyecto', 'bi-download', 'primary', () => exportProjectWithProgress(local.export_url, name)));
            }
            const canDeleteEntry = local
                ? canDelete(kind, local)
                : Boolean(cloud?.can_delete ?? appState.user?.permissions?.can_delete_pdf_plan);
            if (canDeleteEntry && (cloud?.delete_url || local?.delete_url)) {
                const remove = libraryAction('Eliminar proyecto completo', 'bi-trash', 'danger', () => removeLibraryEntry(entry));
                remove.dataset.deletePlan = local?.plan_id || cloud.id;
                row.append(remove);
            }
            container.append(row);
        }
        if (!ownHistory && cloudLoaded && !byId('savedCloudDate')?.value) {
            byId('savedCountBadge').textContent = rows.length;
        }
        update();
    }
    async function removeMatchingDownloads(match) {
        const rows = await window.relOffline?.downloadedPlans().catch(() => []);
        for (const copy of (rows || []).filter(match)) {
            await window.relOffline.clearDownloadedPlan(copy).catch(() => {});
        }
    }
    function keepOnDevice(plan, source) {
        if (!plan || plan.is_draft || plan.has_pending_changes || plan._projectDirty || plan._fromOfflineCache) return;
        window.relOffline?.keepPlan(plan, source).catch(error => {
            if (active?.plan.kind === plan.kind && active.plan.id === plan.id && !active.plan._projectDirty) {
                status(`No se pudo conservar una copia en este dispositivo. ${error.message}`, true, plan.kind);
            }
        });
    }
    async function openLibraryEntry(entry) {
        if (isBusy() || cloudOpening || !(await window.workbookEditor.requestClose())) return;
        const feedback = byId('savedPlansFeedback');
        if (!navigator.onLine) {
            feedback.textContent = 'Sin conexión con la nube. Conéctate para abrir el plano.';
            return;
        }
        const user = appState.user?.id;
        const local = entry.copies[0] || null;
        const shouldOpenFromCloud = Boolean(entry.cloud?.open_url);
        let openedFromCloud = shouldOpenFromCloud;
        cloudOpening = true;
        const slowNow = Boolean(window.appSignalMeter?.isSlow?.());
        let bannerShown = false;
        const showBanner = () => {
            if (!bannerShown) {
                bannerShown = true;
                showSlowCloudSync('Señal lenta: cargando plano de la nube…');
            }
        };
        if (slowNow && (shouldOpenFromCloud || entry.cloud)) showBanner();
        const slowTimer = slowNow ? null : setTimeout(showBanner, 700);
        feedback.textContent = shouldOpenFromCloud ? 'Abriendo el plano, sus hojas y botones…' : 'Abriendo el plano…';
        const cloudOpenUrl = entry.cloud ? `${entry.cloud.open_url}${entry.cloud.cloud_key ? `?cloud_key=${encodeURIComponent(entry.cloud.cloud_key)}` : ''}` : '';
        try {
            let result;
            if (shouldOpenFromCloud) result = await post(cloudOpenUrl);
            else {
                try { result = { plan: await request(local.detail_url) }; }
                catch (error) {
                    if (error.status !== 404 || !entry.cloud) throw error;
                    result = await post(cloudOpenUrl);
                    openedFromCloud = true;
                }
            }
            if (appState.user?.id !== user) return;
            exitFullscreen();
            const opened = await openPlan(result.plan.kind, result.plan, { versionChecked: openedFromCloud });
            if (opened === false) return;
            modalSavedPlans.hide();
            if (openedFromCloud) status(result.warning || 'Plano y Excel abiertos desde la nube.', Boolean(result.warning));
        } catch (error) {
            if (error.status === 404) {
                const missingKey = entry.cloud?.cloud_key || local?.cloud_key || '';
                const missingOrigin = entry.cloud?.id || local?.cloud_origin || '';
                const missingIdentity = { kind: local?.kind || 'pdf', plan_id: local?.plan_id ?? null, cloud_key: missingKey, cloud_origin: missingOrigin };
                cloudRows = cloudRows.filter(item => !matchesDevice(missingIdentity, { ...item, kind: 'pdf', plan_id: null, cloud_origin: item.id }));
                localRows = localRows.filter(item => !matchesDevice(missingIdentity, item));
                writeCachedCloudRows(appState.user?.id, cloudRows);
                renderLibrary();
                feedback.textContent = 'Este plano ya no existe en la nube y se retiró de la lista.';
                await listSaved({quiet: true});
                await showCloudProjects({quiet: true, force: true});
            } else {
                feedback.textContent = error.message;
            }
        } finally {
            clearTimeout(slowTimer);
            cloudOpening = false;
            if (bannerShown) hideSlowCloudSync();
        }
    }
    async function removeLibraryEntry(entry) {
        if (isBusy() || cloudOpening) return;
        const { cloud, copies, name } = entry;
        const local = copies[0];
        if (!cloud) return deletePlan({ kind: local.kind, plan: { ...local, id: local.plan_id } });
        const targetKey = cloud?.cloud_key || local?.cloud_key || '';
        const targetOrigin = cloud?.id || local?.cloud_origin || '';
        const confirmed = window.confirmPlanDeletion
            ? await window.confirmPlanDeletion({
                name,
                date: cloud?.date || local?.date || '',
                markerCount: local?.marker_count ?? null,
                cloudKey: targetKey,
                duplicateWarning: hasDuplicateTitle(name, targetKey, targetOrigin),
                scopeLabel: 'Se eliminará permanentemente de la aplicación, de la base de datos y de Google Drive (sin quedar en la papelera) en todos los dispositivos.',
                actionLabel: 'Sí, eliminar este plano',
            })
            : await window.confirmAppAction('Eliminar plano',
                `¿Eliminar «${name}» de todos los equipos? Se retirarán el PDF y el Excel de la nube y su registro de la base de datos.`,
                'Sí, eliminar este plano', { danger: true });
        if (!confirmed) return;
        if (isBusy() || cloudOpening || !(await window.workbookEditor.requestClose())) return;
        deleting = true;
        update();
        try {
            const result = await post(cloud.delete_url, {
                cloud_key: targetKey,
                excel_id: cloud.excel_id || cloud.workbook || '',
                expected_name: name,
            });
            const identity = { kind: 'pdf', plan_id: null, cloud_key: result.cloud_key || targetKey, cloud_origin: result.cloud_origin || cloud.id };
            for (const id of result.local_ids || []) window.pdfWorkflow.removeDeleted(id, identity);
            cloudRows = cloudRows.filter(item => !matchesDevice(identity, { ...item, kind: 'pdf', plan_id: null, cloud_origin: item.id }));
            writeCachedCloudRows(appState.user?.id, cloudRows);
            await removeMatchingDownloads(device => matchesDevice(identity, device));
            window.relOffline?.notifyCatalogChanged?.({
                action: 'deleted',
                cloud_key: identity.cloud_key,
                cloud_origin: identity.cloud_origin,
            });
        } catch (error) { byId('savedPlansFeedback').textContent = error.message; }
        finally {
            deleting = false;
            update();
            await listSaved({ quiet: true });
            await showCloudProjects({ quiet: true, force: true });
        }
    }
    function showSaved({ mine = false } = {}) {
        ownHistory = mine && Boolean(appState.user?.permissions?.can_history);
        libraryRequestVersion++;
        cloudRequestVersion++;
        localRows = []; cloudRows = []; deviceRows = []; cloudLoaded = false; cloudFailed = false; librarySignature = null;
        byId('savedCloudDate').value = '';
        byId('modalSavedPlans').querySelector('.modal-title').textContent = ownHistory ? 'Historial de mis planos' : 'Planos guardados';
        byId('cloudProjectsStatus').textContent = '';
        byId('savedCloudDate').closest('.col-6').hidden = ownHistory;
        byId('btnCloudProjects').closest('.col-12').hidden = ownHistory;
        modalSavedPlans.show();
        if (!navigator.onLine) {
            renderLibrary();
            return;
        }
        listSaved();
        if (!ownHistory) showCloudProjects({ quiet: false, force: true });
    }
    async function showCloudProjects({ quiet = false, force = false, modal = false } = {}) {
        const user = appState.user?.id;
        if (!user || cloudLoading || ownHistory) return;
        const version = ++cloudRequestVersion;
        cloudLoading = true;
        cloudCheckedAt = Date.now();
        const control = byId('btnCloudProjects');
        const feedback = byId('cloudProjectsStatus');
        control.disabled = true;
        if (!quiet) feedback.textContent = cloudRows.length ? 'Actualizando lista de la nube…' : 'Consultando la nube…';
        try {
            const query = force ? '?refresh=1' : (modal ? '?modal=1' : '');
            const { plans, deleted = [], catalog_revision = '', purged_local_ids = [], can_delete_plans } = await request(`/api/projects/cloud/${query}`);
            if (appState.user?.id !== user || version !== cloudRequestVersion) return;
            syncUserDeletePermission(can_delete_plans);
            const tombstones = Array.isArray(deleted) ? deleted : [];
            if (tombstones.length) {
                const deletedKeys = new Set(tombstones.map(item => item?.cloud_key).filter(Boolean));
                const deletedOrigins = new Set(tombstones.map(item => item?.cloud_origin).filter(Boolean));
                const isDeletedItem = item => Boolean(
                    (item?.cloud_key && deletedKeys.has(item.cloud_key))
                    || (item?.cloud_origin && deletedOrigins.has(item.cloud_origin))
                );
                await window.relOffline?.purgeByTombstones?.(tombstones);
                deviceRows = deviceRows.filter(item => !isDeletedItem(item));
                const openPlanRef = window.pdfWorkflow?.currentPlan;
                if (openPlanRef && !deleting && isDeletedItem(openPlanRef) && !(await isOpenPlanProtectedFromDeletion(openPlanRef))) {
                    const openPlanId = openPlanRef.original_plan_id || openPlanRef.id;
                    window.pdfWorkflow.removeDeleted(openPlanId, {
                        cloud_key: openPlanRef.cloud_key,
                        cloud_origin: openPlanRef.cloud_origin,
                    });
                    window.planExcel?.reset();
                    status('Este plano fue eliminado desde otro dispositivo.', false);
                }
            }
            const revChanged = Boolean(catalog_revision && catalog_revision !== lastCatalogRevision);
            if (catalog_revision) lastCatalogRevision = catalog_revision;
            cloudRows = plans;
            cloudLoaded = true;
            cloudFailed = false;
            writeCachedCloudRows(user, plans);
            feedback.textContent = '';
            renderLibrary();
            if (Array.isArray(purged_local_ids) && purged_local_ids.length) {
                await listSaved({ quiet: true });
            } else if (revChanged && byId('modalSavedPlans').classList.contains('show')) {
                await listSaved({ quiet: true });
            }
        } catch (error) {
            if (appState.user?.id === user && version === cloudRequestVersion) {
                cloudFailed = true;
                feedback.textContent = error.message;
                renderLibrary();
            }
        } finally {
            cloudLoading = false;
            control.disabled = false;
            if (version !== cloudRequestVersion && appState.user?.id === user && byId('modalSavedPlans').classList.contains('show')) showCloudProjects({ quiet, force, modal });
        }
    }
    byId('btnCloudProjects').addEventListener('click', () => {
        showCloudProjects({ force: true });
        listSaved({ quiet: true });
    });
    for (const id of ['btnMyPlans', 'menuItemMyPlans']) byId(id)?.addEventListener('click', event => {
        event.preventDefault(); showSaved({ mine: true });
    });
    for (const id of ['savedCloudOrder', 'savedCloudDate']) byId(id).addEventListener('change', renderLibrary);
    window.addEventListener('offline', () => {
        if (byId('modalSavedPlans').classList.contains('show')) renderLibrary();
    });
    byId('modalSavedPlans').addEventListener('hidden.bs.modal', () => {
        ownHistory = false;
        libraryRequestVersion++;
        cloudRequestVersion++;
        cloudRows = [];
        cloudLoaded = false;
        cloudFailed = false;
        localRows = [];
        deviceRows = [];
        librarySignature = null;
    });
    function synchronize(refreshCloud = false) {
        if (!appState.user || !navigator.onLine || document.hidden || saving || deleting || active?.isBusy?.() || libraryLoading) return;
        const showingLibrary = byId('modalSavedPlans').classList.contains('show');
        if (!showingLibrary && !active) return;
        localCheckedAt = Date.now();
        listSaved({ quiet: true, statusOnly: !showingLibrary });
        if (showingLibrary && refreshCloud && Date.now() - cloudCheckedAt >= 2500) showCloudProjects({ quiet: true, modal: true });
    }
    window.addEventListener('pwa-catalog-changed', ({ detail }) => {
        if (detail?.action === 'deleted') {
            const openPlanRef = window.pdfWorkflow?.currentPlan;
            const matchKey = Boolean(detail.cloud_key && openPlanRef?.cloud_key === detail.cloud_key);
            const matchOrigin = Boolean(detail.cloud_origin && openPlanRef?.cloud_origin === detail.cloud_origin);
            if (openPlanRef && !deleting && (matchKey || matchOrigin)) {
                window.pdfWorkflow.removeDeleted(openPlanRef.original_plan_id || openPlanRef.id, {
                    cloud_key: detail.cloud_key,
                    cloud_origin: detail.cloud_origin,
                });
                window.planExcel?.reset();
                status('Este plano fue eliminado en otra pestaña.', false);
            }
            cloudRows = cloudRows.filter(item =>
                !(detail.cloud_key && item.cloud_key === detail.cloud_key)
                && !(detail.cloud_origin && item.id === detail.cloud_origin)
            );
            writeCachedCloudRows(appState.user?.id, cloudRows);
            renderLibrary();
        }
        if (byId('modalSavedPlans').classList.contains('show') && navigator.onLine && !libraryLoading) {
            listSaved({ quiet: true });
            showCloudProjects({ quiet: true, force: true });
        }
    });
    window.addEventListener('focus', () => synchronize(true));
    window.addEventListener('pageshow', () => synchronize(true));
    window.addEventListener('online', () => synchronize(true));
    window.addEventListener('beforeunload', event => {
        if (saving) {
            event.preventDefault();
            event.returnValue = '';
        }
    });
    document.addEventListener('visibilitychange', () => { if (!document.hidden) synchronize(true); });
    setInterval(() => {
        const showingLibrary = byId('modalSavedPlans').classList.contains('show');
        const pending = ['pending', 'uploaded', 'partial'].includes(active?.plan.cloud_status);
        const interval = pending ? 2000 : (showingLibrary ? 2500 : (window.planosNative ? 45000 : 15000));
        if (Date.now() - localCheckedAt >= interval) synchronize(showingLibrary);
    }, 1000);
    async function openPlan(kind, plan, options) {
        if (kind === 'pdf') return window.pdfWorkflow.open(plan, options);
        return window.planWorkflow.open(plan, options);
    }

    const PICKER_CONTEXT_KEY = 'planos.android.pickerContext';
    let pickerRestoreInProgress = false;
    function readValidPickerContext() {
        if (!appState.user?.id) return null;
        let raw;
        try { raw = localStorage.getItem(PICKER_CONTEXT_KEY); } catch (_) { return null; }
        if (!raw) return null;
        let context;
        try { context = JSON.parse(raw); } catch (_) {
            try { localStorage.removeItem(PICKER_CONTEXT_KEY); } catch (_) {}
            return null;
        }
        if (!context || context.userId !== appState.user.id || Date.now() - Number(context.savedAt || 0) > 600_000) {
            try { localStorage.removeItem(PICKER_CONTEXT_KEY); } catch (_) {}
            return null;
        }
        return context;
    }
    function hasPendingPickerRestore() {
        return Boolean(readValidPickerContext());
    }
    function waitForPickedFileReady() {
        return new Promise(resolve => {
            let settled = false;
            let visibleTimer = null;
            const finish = () => {
                if (settled) return;
                settled = true;
                clearTimeout(visibleTimer);
                window.removeEventListener('planos-picked-file-ready', finish);
                document.removeEventListener('visibilitychange', onVisibility);
                resolve();
            };
            const armVisibleTimeout = () => {
                if (!document.hidden && visibleTimer === null) {
                    visibleTimer = setTimeout(finish, 4000);
                }
            };
            const onVisibility = () => armVisibleTimeout();
            window.addEventListener('planos-picked-file-ready', finish, { once: true });
            document.addEventListener('visibilitychange', onVisibility);
            armVisibleTimeout();
        });
    }
    function base64ToFile(meta) {
        if (!meta?.base64) return null;
        const binary = atob(meta.base64);
        const bytes = new Uint8Array(binary.length);
        for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
        return new File([bytes], meta.name || 'archivo.xlsx', { type: meta.mime || 'application/octet-stream' });
    }
    async function restoreAfterPicker() {
        if (pickerRestoreInProgress) return false;
        const context = readValidPickerContext();
        if (!context) return false;
        pickerRestoreInProgress = true;
        let nativeToken = '';
        try {
            let nativeResult = null;
            if (window.planosNative) {
                nativeResult = await window.planosNative.bridge('consume-picked-file').catch(() => null);
                if (nativeResult?.pending) {
                    await waitForPickedFileReady();
                    if (appState.user?.id !== context.userId) return false;
                    nativeResult = await window.planosNative.bridge('consume-picked-file').catch(() => null);
                }
            }
            if (nativeResult?.pending) return false;
            nativeToken = nativeResult?.file?.token || '';
            const shouldRestore = Boolean(
                nativeResult?.recreated || nativeResult?.file || nativeResult?.cancelled ||
                (context.pickerKind === 'pdf-import' && Date.now() - Number(context.savedAt || 0) < 120_000) ||
                (!active && Date.now() - Number(context.savedAt || 0) < 120_000)
            );
            if (!shouldRestore) return false;
            try { localStorage.removeItem(PICKER_CONTEXT_KEY); } catch (_) {}
            let file = null;
            if (!nativeResult?.cancelled && nativeResult?.file) {
                if (nativeResult.file.url) {
                    const fileResponse = await fetch(nativeResult.file.url, { cache: 'no-store' });
                    if (fileResponse.ok) {
                        const blob = await fileResponse.blob();
                        file = new File([blob], nativeResult.file.name || 'archivo', { type: nativeResult.file.mime || blob.type || 'application/octet-stream' });
                    }
                } else if (nativeResult.file.base64) {
                    file = base64ToFile(nativeResult.file);
                }
            }
            if (context.pickerKind === 'pdf-import') {
                if (!nativeResult?.cancelled && file && window.pdfWorkflow?.restorePicker) {
                    await window.pdfWorkflow.restorePicker(context, file);
                } else {
                    const pdfView = byId('viewImportPDF');
                    if (pdfView) switchView(pdfView);
                }
                return true;
            }
            if (!active) {
                let plan;
                try { plan = await request(context.detailUrl); }
                catch (error) {
                    if (error.status !== 404 || !context.publishedDetailUrl) throw error;
                    plan = await request(context.publishedDetailUrl);
                }
                if (appState.user?.id !== context.userId) return false;
                const opened = await openPlan(context.kind, plan, { versionChecked: true, resumeDraft: Boolean(plan.is_draft) });
                if (opened === false) return false;
            }
            if (active && context.page > 1 && Number(active.viewer?.pageNumber || 1) !== context.page) {
                await active.viewer?.setPage?.(context.page).catch(() => {});
            }
            if (active && context.fullscreen && !full) await enterFullscreen().catch(() => {});
            if (active && context.selectedMarkerId) {
                if (active.kind === 'pdf') await window.pdfWorkflow?.select?.(context.selectedMarkerId, false);
                else window.planWorkflow?.select?.(context.selectedMarkerId);
            }
            if (window.planExcel?.restorePicker) {
                await window.planExcel.restorePicker(context, file, { cancelled: Boolean(nativeResult?.cancelled) });
            }
            return true;
        } catch (error) {
            status(error.message || 'No se pudo recuperar el archivo seleccionado.', true);
            return false;
        } finally {
            if (nativeToken && window.planosNative?.bridge) {
                window.planosNative.bridge('clear-picked-file', { token: nativeToken }).catch(() => {});
            }
            pickerRestoreInProgress = false;
        }
    }
    window.addEventListener('planos-picked-file-ready', () => { restoreAfterPicker(); });

    byId('btnPlanFullscreenMenu').addEventListener('click', () => setMenu(fullMenu.hidden));
    byId('btnExitPlanFullscreen').addEventListener('click', exitFullscreen);
    byId('fullscreenDeletePlan').addEventListener('click', () => deletePlan());
    byId('fullscreenAddMarker').addEventListener('click', () => {
        if (active && !isBusy()) active.setMode(byId('fullscreenAddMarker').getAttribute('aria-pressed') === 'true' ? 'explore' : 'add');
    });
    byId('fullscreenMoveMarkerQuick').addEventListener('click', () => {
        if (active && !isBusy() && canMove()) active.setMode(byId('fullscreenMoveMarkerQuick').getAttribute('aria-pressed') === 'true' ? 'explore' : 'move');
    });
    function modeChanged(mode, copying = false) {
        resetOutsideClicks();
        window.planSectors?.leaveSelection();
        for (const [id, value] of [['fullscreenAddMarker', 'add'], ['fullscreenMoveMarkerQuick', 'move']]) byId(id).setAttribute('aria-pressed', String(mode === value));
        if (copying) status('Elige dónde colocar la copia del botón.');
    }
    byId('fullscreenPage').addEventListener('change', async (event) => {
        try { await active?.viewer.setPage(Number(event.target.value)); } catch (error) { status(error.message, true); }
    });
    fullMenu.addEventListener('click', (event) => {
        const action = event.target.closest('[data-project-action]')?.dataset.projectAction;
        if (!action || !active) return;
        setMenu(false);
        if (['explore', 'add', 'move'].includes(action)) {
            if (action === 'move' && !canMove()) return;
            active.setMode(action);
            status(action === 'add' ? 'Toque el plano donde desea agregar el botón.' : action === 'move' ? 'Arrastre el botón que desea mover.' : 'Arrastre para recorrer el plano.');
        } else if (action === 'saved-motors') window.pieceLibrary?.chooseForTarget();
        else if (action === 'export') exportActive();
        else if (action === 'absolute') enterAbsolute();
        else if (action === 'permissions') managePermissions();
        else if (action === 'fit') active.viewer.fit();
        else if (action === 'zoom-in') active.viewer.zoom(1.4);
        else if (action === 'zoom-out') active.viewer.zoom(1/1.4);
    });
    document.addEventListener('click', (event) => { if (full && event.target.matches('input[type="file"]')) pickingFile = true; }, true);
    document.addEventListener('change', (event) => { if (event.target.matches('input[type="file"]')) pickingFile = false; });
    document.addEventListener('cancel', (event) => { if (event.target.matches('input[type="file"]')) pickingFile = false; }, true);
    document.addEventListener('fullscreenchange', () => {
        if (!document.fullscreenElement && full && fullscreenOwned) {
            // Mobile file pickers can leave native fullscreen. Keep the same
            // workspace open while the user chooses a document.
            if (pickingFile) fullscreenOwned = false;
            else exitFullscreen();
        }
    });
    document.addEventListener('keydown', (event) => {
        if (event.key !== 'Escape' || !full || window.workbookEditor.visible || window.planSectors?.editing || window.planSectors?.selecting || window.planExcel?.pickingColor || !byId('pdfMarkerDialog').hidden || document.querySelector('.modal.show, dialog[open]')) return;
        event.preventDefault();
        if (absolute) leaveAbsolute(); else if (!fullMenu.hidden) setMenu(false); else exitFullscreen();
    });
    overlay.addEventListener('pointerdown', (event) => { if (!fullMenu.contains(event.target) && !byId('btnPlanFullscreenMenu').contains(event.target)) setMenu(false); });
    for (const prefix of ['Cad', 'Pdf']) {
        const permissionButton = document.createElement('button');
        permissionButton.id = `btn${prefix}PlanPermissions`;
        permissionButton.type = 'button';
        permissionButton.className = 'btn btn-outline-primary btn-sm';
        permissionButton.textContent = 'Permisos de edición';
        permissionButton.hidden = true;
        permissionButton.onclick = managePermissions;
        byId(`btn${prefix}ExportProject`).before(permissionButton);
        byId(`btn${prefix}Fullscreen`).addEventListener('click', enterFullscreen);
        byId(`btnDelete${prefix}Plan`).addEventListener('click', () => deletePlan());
        byId(`btn${prefix}ExportProject`).addEventListener('click', exportActive);
        byId(`btn${prefix}AssignListing`)?.addEventListener('click', configureListing);
        byId(`btn${prefix}OpenListing`)?.addEventListener('click', openListing);
    }
    byId('btnSavedPlans').addEventListener('click', showSaved);
    byId('btnImportProject').addEventListener('click', () => byId('projectFileInput').click());
    byId('projectFileInput').addEventListener('change', async (event) => {
        const file = event.target.files[0];
        event.target.value = '';
        if (!file || isBusy()) return;
        if (!(await window.workbookEditor?.requestClose?.())) return;
        if (!/\.planproj$/i.test(file.name) || !file.size || file.size > 100 * 1024 * 1024) {
            byId('pdfError').textContent = 'Selecciona un proyecto .planproj con contenido y de hasta 100 MB.';
            byId('pdfError').hidden = false;
            return;
        }
        byId('btnImportProject').disabled = true;
        byId('pdfStatus').textContent = 'Importando proyecto, botones y Excel…';
        try {
            const body = new FormData();
            body.append('file', file);
            const data = await request('/api/projects/import/', { method: 'POST', body });
            if (await openPlan(data.kind, data.plan) === false) return;
            status('Proyecto importado con sus botones y archivos. Auto guardado activo.');
        } catch (error) { byId('pdfStatus').textContent = ''; byId('pdfError').textContent = error.message; byId('pdfError').hidden = false; }
        finally { byId('btnImportProject').disabled = false; }
    });
    document.addEventListener('workbook:saved', dirty);
    function trackImportedPlan(plan) {
        if (!plan || plan.auto_save !== true || absolute) return;
        const jobId = ++autoSaveJobId;
        clearAutoSaveTimers();
        autoSaveAnchorSpec = () => byId('pdfPlanName') || byId('btnPdfSaved');
        autoSaveLastResult = plan;
        const startedAt = performance.now();
        autoSaveBar.hidden = false;
        autoSaveBar.dataset.state = 'uploading';
        autoSaveLabel.textContent = 'Subiendo plano PDF a la nube…';
        autoSaveTimerEl.textContent = '0,0 s';
        autoSaveProgressEl.value = 20;
        autoSaveDetailEl.textContent = 'Preparando archivos para la nube…';
        positionAutoSaveBar();
        startAutoSavePositionLoop();
        autoSaveTickTimer = setInterval(() => {
            if (autoSaveJobId === jobId) autoSaveTimerEl.textContent = formatElapsed(performance.now() - startedAt);
        }, 100);
        awaitAutoSaveCloud(jobId, plan, 0, startedAt, 'PDF guardado en la nube');
    }
    window.projectWorkspace = {
        get active() { return active; }, get full() { return full; }, get absolute() { return absolute; }, get selected() { return selectedActions; },
        preparePlan, trackAutoSaveUpload, trackImportedPlan, showSlowCloudSync, hideSlowCloudSync, showPlanConflict, hidePlanConflict, checkPlanConflicts, syncFromCloud, hasPendingPickerRestore, restoreAfterPicker,
        activate, deactivate, selection, dirty, update, exportActive, listSaved, showSaved, exitFullscreen, deletePlan, modeChanged, keepOnDevice,
        saveActive: async () => true, toggleAutoSave: async () => true,
        reportStatus(message, error = false) { status(message, error); },
        reportError(message) { status(message, true); },
        reset() {
            hideAutoSaveBar();
            hideSlowCloudSync();
            hidePlanConflict();
            permissionDialog.close();
            libraryRequestVersion += 1;
            libraryLoading = false;
            localRows = []; cloudRows = []; cloudLoaded = false; deviceRows = []; librarySignature = null;
            exitFullscreen(); active = null; selection(null); window.planExcel?.reset(); update();
        },
    };
})();
