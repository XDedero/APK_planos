/* PDF and DXF share one project, saved-plan library and fullscreen workspace. */
(() => {
    const byId = (id) => document.getElementById(id);
    let active = null, saving = false, pendingAutoSave = null, deleting = false, full = false, placeholder = null, originalViewport = null;
    let selectedActions = null;
    let previousOverflow = '', fullscreenOwned = false;
    let pickingFile = false;
    let absolute = false, absoluteTimer = null;
    let libraryRequestVersion = 0, libraryLoading = false, librarySignature = null;
    let localRows = [], cloudRows = [], deviceRows = [];
    let ownHistory = false;
    let cloudRequestVersion = 0, cloudLoading = false, cloudOpening = false, cloudCheckedAt = 0;
    let localCheckedAt = 0;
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
          <button type="button" data-project-action="assign-listing">Añadir listado</button>
          <button type="button" data-project-action="open-listing" id="fullscreenOpenListing">Ver listados</button>
          <button type="button" data-project-action="save" id="fullscreenSaveMenu" hidden>Guardar plano</button>
          <button type="button" data-project-action="export">Exportar proyecto</button>
          <button type="button" data-project-action="absolute" id="fullscreenAbsolute">Plano absoluto</button>
          <button type="button" data-project-action="toggle-auto-save" id="fullscreenAutoSave" aria-pressed="false" hidden>Auto guardado: Desactivado</button>
          <button type="button" data-project-action="permissions" id="fullscreenPermissions" hidden>Permisos de edición</button>
          <div class="fullscreen-zoom-actions"><button type="button" data-project-action="zoom-out" aria-label="Alejar">−</button><button type="button" data-project-action="fit">Ajustar</button><button type="button" data-project-action="zoom-in" aria-label="Ampliar">+</button></div>
        </nav>
        <button type="button" id="absoluteBack" class="absolute-back" aria-label="Volver a pantalla completa" hidden>← Volver</button>
        <div id="fullscreenPlanViewport" class="fullscreen-plan-viewport"></div>
        <div class="plan-quick-actions" aria-label="Acciones del plano">
          <button type="button" id="fullscreenAddMarker" aria-label="Añadir botón al plano" title="Añadir botón al plano" aria-pressed="false"><i class="bi bi-plus-circle" aria-hidden="true"></i><span>Botón</span></button>
          <button type="button" id="fullscreenMoveMarkerQuick" aria-pressed="false" hidden><i class="bi bi-arrows-move" aria-hidden="true"></i><span>Mover</span></button>
          <button type="button" id="fullscreenEditSectors" aria-pressed="false" hidden><i class="bi bi-bounding-box" aria-hidden="true"></i><span>Editar sectores</span></button>
          <button type="button" id="fullscreenSavePlan" class="quick-save" hidden><i class="bi bi-floppy" aria-hidden="true"></i><span>Guardar plano</span></button>
          <button type="button" id="fullscreenDeletePlan" class="quick-danger" hidden><i class="bi bi-trash" aria-hidden="true"></i><span>Eliminar plano</span></button>
        </div>
        <div id="fullscreenSelection" class="fullscreen-selection" hidden><span id="fullscreenSelectionName"></span><button type="button" id="fullscreenAdjustArea" hidden>Ajustar radio</button></div>
        <p id="fullscreenPlanStatus" class="fullscreen-plan-status" role="status"></p>`;
    document.body.append(overlay);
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
        permissionDialog.showModal();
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
        return /sin conexión con la nube|no se pudo completar el envío|otra operación en curso|no se pudo conectar al servicio compartido|servidor temporalmente/i.test(String(message || ''));
    }
    async function awaitAutoSaveCloud(jobId, plan, targetRevision, startedAt, doneLabel) {
        const kind = plan.kind;
        const originalId = plan.original_plan_id || plan.id;
        const statusUrl = `/api/projects/?status=1&${encodeURIComponent(kind)}=${encodeURIComponent(originalId)}`;
        const deadline = Date.now() + 120_000;
        const pollDelays = [150, 150, 200, 250, 400];
        let uploadedSince = 0, pollIndex = 0, errorGraceUntil = 0;
        while (autoSaveJobId === jobId && Date.now() < deadline) {
            const delayMs = pollDelays[Math.min(pollIndex++, pollDelays.length - 1)];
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
                if (saved.cloud_status === 'error') {
                    if (isRetryableCloudError(saved.cloud_error) && (!errorGraceUntil || Date.now() < errorGraceUntil)) {
                        errorGraceUntil ||= Date.now() + 6500;
                        autoSaveProgressEl.value = Math.max(40, autoSaveProgressEl.value || 40);
                        autoSaveDetailEl.textContent = 'Reintentando conexión con la nube…';
                        continue;
                    }
                    finishAutoSaveBar(jobId, 'error', {
                        detail: saved.cloud_error || 'Error al subir a la nube.',
                        elapsedMs: performance.now() - startedAt,
                        hideAfterMs: 5000,
                    });
                    return;
                }
                errorGraceUntil = 0;
                const archived = Number(saved.live_archived_revision || 0);
                if (targetRevision && archived < targetRevision) {
                    autoSaveProgressEl.value = 35;
                    autoSaveDetailEl.textContent = 'Preparando archivos para la nube…';
                    continue;
                }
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
                        detail: 'Sin conexión · Pendiente de subir a la nube',
                        elapsedMs: performance.now() - startedAt,
                        hideAfterMs: 4000,
                    });
                    return;
                }
            }
        }
        if (autoSaveJobId === jobId) hideAutoSaveBar();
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
                    detail: 'Sin conexión · Pendiente de subir a la nube',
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
    function canSave(kind = active?.kind) {
        const permissions = rights(kind);
        const targetPlan = active && active.kind === kind ? active.plan : null;
        if (targetPlan?.auto_save === true) return false;
        return active?.kind === kind && active.plan.is_draft === true && permissions.can_assign === true
            && permissions[kind === 'pdf' ? 'can_save_pdf_plan' : 'can_save_plan'] === true
            && (Boolean(window.relOffline) || !active.plan.saved_at || !window.relOffline?.offline);
    }
    function canToggleAutoSave(kind = active?.kind, plan = null) { return Boolean(rights(kind, plan).can_toggle_auto_save); }
    function canDelete(kind = active?.kind, plan = null) { return Boolean(rights(kind, plan)[kind === 'pdf' ? 'can_delete_pdf_plan' : 'can_delete_plan']); }
    function canDeleteMarker() { return Boolean(rights()[active?.kind === 'pdf' ? 'can_delete_pdf_marker' : 'can_delete_cad_marker']); }
    function isBusy() { return saving || deleting || (!window.planosNative && active?.plan.cloud_status === 'pending' && !active?.plan.auto_save) || Boolean(active?.isBusy?.()); }
    function update() {
        window.planSectors?.render(active);
        window.planDisplay?.render(active, selectedActions);
        byId('cadProjectActions').hidden = !appState.currentPlan;
        for (const button of byId('savedPlansContainer').querySelectorAll('[data-delete-plan]')) button.disabled = isBusy();
        for (const [kind, prefix] of [['pdf', 'Pdf'], ['dxf', 'Cad']]) {
            const listing = active?.kind === kind ? active.plan.listing : null;
            if (active?.kind === kind) byId(`btn${prefix}OpenListing`).hidden = !listing;
            const copy = byId(`btn${prefix}CopyButton`);
            copy.hidden = rights(kind).can_copy_button !== true;
            copy.disabled = copy.hidden || !selectedActions || isBusy();
            byId(`btn${prefix}SavePlan`).hidden = !canSave(kind);
            byId(`btn${prefix}SavePlan`).disabled = isBusy();
            const toggleAllowed = active?.kind === kind && canToggleAutoSave(kind);
            const wrap = byId(`${prefix === 'Pdf' ? 'pdf' : 'cad'}AutoSaveWrap`);
            const input = byId(`${prefix === 'Pdf' ? 'pdf' : 'cad'}AutoSaveToggle`);
            wrap.hidden = !toggleAllowed;
            input.checked = Boolean(active?.kind === kind && (pendingAutoSave !== null ? pendingAutoSave : active.plan.auto_save));
            input.disabled = !toggleAllowed || isBusy() || Boolean(window.relOffline?.offline) || !navigator.onLine;
            byId(`btnDelete${prefix}Plan`).disabled = isBusy();
        }
        const editable = Boolean(rights().can_assign);
        byId('fullscreenAddMarker').hidden = !editable;
        fullMenu.querySelector('[data-project-action="export"]').hidden = rights().can_export === false;
        fullMenu.querySelector('[data-project-action="add"]').hidden = !editable;
        for (const action of ['saved-motors', 'assign-listing']) fullMenu.querySelector(`[data-project-action="${action}"]`).hidden = !rights().can_change_plan;
        for (const prefix of ['Pdf', 'Cad']) {
            const kind = prefix === 'Pdf' ? 'pdf' : 'dxf';
            byId(`btn${prefix}AssignListing`).hidden = !rights(kind).can_change_plan;
            byId(`btn${prefix}ExportProject`).hidden = rights(kind).can_export === false;
        }
        byId('fullscreenSavePlan').hidden = byId('fullscreenSaveMenu').hidden = !active || !canSave();
        const fullAutoSave = byId('fullscreenAutoSave');
        const autoEnabled = Boolean(pendingAutoSave !== null ? pendingAutoSave : active?.plan.auto_save);
        fullAutoSave.hidden = !active || !canToggleAutoSave();
        fullAutoSave.setAttribute('aria-pressed', String(autoEnabled));
        fullAutoSave.textContent = autoEnabled ? 'Auto guardado: Activado' : 'Auto guardado: Desactivado';
        fullAutoSave.disabled = fullAutoSave.hidden || isBusy() || Boolean(window.relOffline?.offline) || !navigator.onLine;
        byId('fullscreenDeletePlan').hidden = !active || !canDelete();
        byId('fullscreenMoveMarkerQuick').hidden = !active || !canMove();
        byId('fullscreenPermissions').hidden = !rights().can_manage_plan_permissions;
        for (const [kind, prefix] of [['pdf', 'Pdf'], ['dxf', 'Cad']]) {
            byId(`btn${prefix}PlanPermissions`).hidden = !rights(kind).can_manage_plan_permissions;
        }
        renderSidebarActions();
        for (const id of ['fullscreenSavePlan', 'fullscreenSaveMenu', 'fullscreenDeletePlan', 'fullscreenAddMarker', 'fullscreenMoveMarkerQuick']) byId(id).disabled = isBusy();
        renderUploadProgress();
        if (!active) return;
        const isAuto = Boolean(active.plan.auto_save);
        const saveState = active.plan._queuedOfflineSave ? 'Pendiente de sincronizar'
            : saving ? 'Guardando…'
            : active.plan._saveRequestError ? 'Guardado pendiente'
            : active.plan.cloud_status === 'pending' ? 'Subiendo a la nube…'
            : isAuto ? (active.plan.cloud_status === 'synced' ? 'Auto guardado · En la nube'
                : active.plan.cloud_status === 'uploaded' ? 'Auto guardado · Confirmando registro…' : 'Auto guardado activo')
            : !active.plan.saved_at ? 'Sin guardar'
            : active.plan._projectDirty ? 'Cambios pendientes'
            : active.plan.cloud_status === 'synced' ? 'Almacenado en la nube'
            : active.plan.cloud_status === 'uploaded' ? 'En la nube · Confirmando registro…'
            : 'Guardado en este dispositivo';
        const badge = byId(active.kind === 'pdf' ? 'pdfSaveBadge' : 'cadSaveBadge');
        badge.textContent = saveState;
        badge.classList.toggle('has-changes', saving || Boolean(active.plan._queuedOfflineSave) || Boolean(active.plan._saveRequestError) || (!isAuto && active.plan._projectDirty) || active.plan.cloud_status !== 'synced');
        byId('fullscreenPlanName').textContent = `${active.plan.name} · ${active.kind.toUpperCase()}`;
        const owner = active.plan.owner_name || 'Sin información';
        byId(active.kind === 'pdf' ? 'pdfPlanOwner' : 'cadPlanOwner').textContent = owner;
        byId('fullscreenPlanOwner').textContent = owner;
        byId('fullscreenOpenListing').hidden = !active.plan.listing;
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
        if (!active || active.kind !== configuration.kind || active.plan.id !== configuration.plan.id) selection(null);
        if (full && !samePlan) exitFullscreen();
        active = configuration;
        mountButtonList(configuration);
        update();
        if (!full) {
            const isAuto = Boolean(active.plan.auto_save);
            status(active.plan._queuedOfflineSave ? 'Pendiente de sincronizar'
                : isAuto ? (active.plan.cloud_status === 'pending' ? 'Auto guardado · Subiendo a la nube…' : 'Auto guardado activo')
                : active.plan._projectDirty ? 'Cambios pendientes'
                : active.plan.saved_at ? (cloudMessages[active.plan.cloud_status] || cloudMessages.local) : 'Plano sin guardar');
        }
    }
    function deactivate(kind) {
        if (active?.kind !== kind) return;
        hideAutoSaveBar();
        exitFullscreen();
        active = null;
        selection(null);
        update();
    }
    let checkingChanges = false;
    let editEpoch = 0;
    function dirty() {
        editEpoch++;
        if (!active) return;
        if (active.plan.auto_save) {
            active.plan._projectDirty = false;
            status(active.plan._queuedOfflineSave ? 'Pendiente de sincronizar' : 'Auto guardado');
        } else {
            active.plan._projectDirty = true;
            status('Cambios pendientes');
        }
        update();
    }
    function swapPlan(kind, plan) {
        if (kind === 'pdf') window.pdfWorkflow?.swapPlan?.(plan);
        else window.planWorkflow?.swapPlan?.(plan);
    }

    let offlineSaveDialog = null, offlineSaveTimer = null;
    function showOfflineSaveNotice(planName) {
        if (!offlineSaveDialog) {
            offlineSaveDialog = document.createElement('dialog');
            offlineSaveDialog.id = 'offlineSaveNotice';
            offlineSaveDialog.className = 'offline-save-modal';
            offlineSaveDialog.innerHTML = `
              <h3 class="h6 mb-2">Guardado en este dispositivo</h3>
              <p class="small mb-3" data-offline-save-text></p>
              <button type="button" class="btn btn-primary btn-sm w-100" data-offline-save-close>Entendido</button>`;
            offlineSaveDialog.querySelector('[data-offline-save-close]').onclick = () => offlineSaveDialog.close();
            offlineSaveDialog.addEventListener('close', () => { clearTimeout(offlineSaveTimer); offlineSaveTimer = null; });
            document.body.append(offlineSaveDialog);
        }
        offlineSaveDialog.querySelector('[data-offline-save-text]').textContent =
            `Los cambios de «${planName || 'este plano'}» quedaron guardados localmente y se subirán automáticamente a la nube cuando haya conexión.`;
        clearTimeout(offlineSaveTimer);
        if (!offlineSaveDialog.open) offlineSaveDialog.showModal();
        offlineSaveTimer = setTimeout(() => { if (offlineSaveDialog.open) offlineSaveDialog.close(); }, 5500);
    }

    async function buildPlanFallback(current) {
        if (current.kind !== 'pdf') return null;
        const filename = current.plan.name.toLowerCase().endsWith('.pdf') ? current.plan.name : `${current.plan.name}.pdf`;
        let file = current.plan._localSourceFile || null;
        if (!file && current.viewer?.document?.getData) {
            const bytes = await current.viewer.document.getData().catch(() => null);
            if (bytes?.byteLength) file = new File([bytes], filename, { type: 'application/pdf' });
        }
        if (!file && window.relOffline?.planSource) {
            const blob = await window.relOffline.planSource(current.plan).catch(() => null);
            if (blob?.size) file = new File([blob], filename, { type: 'application/pdf' });
        }
        if (!file || !file.size || file.size > 20 * 1024 * 1024) return null;
        return {
            file,
            name: current.plan.name,
            sectors: JSON.parse(JSON.stringify(current.plan.sectors || [])),
            display_settings: JSON.parse(JSON.stringify(current.plan.display_settings || {})),
            markers: (current.plan.markers || []).map(marker => ({
                page: marker.page,
                x: marker.x,
                y: marker.y,
                label: marker.label || '',
                sector_id: marker.sector_id ?? null,
                category_id: marker.category_id ? String(marker.category_id) : null,
                category_name: marker.category_name || '',
                button_color: marker.button_color || '',
                button_scale: marker.button_scale ?? 1,
                show_description: Boolean(marker.show_description),
                descriptions: marker.descriptions ? JSON.parse(JSON.stringify(marker.descriptions)) : null,
                has_area: Boolean(marker.has_area),
                area_shape: marker.area_shape || 'ellipse',
                area_radius_x: marker.area_radius_x ?? null,
                area_radius_y: marker.area_radius_y ?? null,
                area_color: marker.area_color || 'rgba(59, 130, 246, 0.25)',
                maintenance: marker.maintenance ? {
                    last_date: marker.maintenance.last_date,
                    interval: marker.maintenance.interval,
                    unit: marker.maintenance.unit,
                } : null,
                ...(marker._localSheetFile ? { sheet: marker._localSheetFile } : {}),
            })),
        };
    }

    async function saveActive() {
        if (!active || isBusy() || !canSave()) return false;
        const current = active;
        const canQueueOffline = Boolean(window.relOffline?.queueProjectSave && window.relOffline?.newToken);
        const token = canQueueOffline ? window.relOffline.newToken() : null;
        current.plan._saveRequestError = '';
        saving = true;
        update();
        status('Guardando plano, botones, fichas y listado…');
        try {
            const editor = window.workbookEditor;
            if (editor?.visible) {
                if (editor.busy) {
                    status('Espere a que termine la operación de Excel antes de guardar.', true);
                    return false;
                }
                editor.commitAll();
                if (editor.hasUnsavedChanges && !(await editor.save())) {
                    status('El plano no se guardó. Revise los cambios de la ficha abierta.', true);
                    return false;
                }
            }
            if (window.planDisplay && !(await window.planDisplay.flush())) {
                if (!canQueueOffline || !window.relOffline.offline) return false;
            }
            if (current.applyArea && !(await current.applyArea())) {
                if (!canQueueOffline || !window.relOffline.offline) return false;
            }
            const local = canQueueOffline ? await window.relOffline.state().catch(() => null) : null;
            const ownRows = (local?.rows || []).filter(row => row.projectDetail === current.plan.detail_url || (row.kind === 'project-save' && row.detail === current.plan.detail_url));
            const ownConflict = ownRows.find(row => row.conflict);
            if (ownConflict) {
                status(ownConflict.conflict, true);
                window.relPWA?.open();
                return false;
            }
            if (canQueueOffline && window.relOffline.offline) {
                return await queueOfflineSave(current, token);
            }
            if (canQueueOffline && ownRows.length) {
                await window.relOffline.sync().catch(() => {});
                const after = await window.relOffline.state().catch(() => null);
                const remaining = (after?.rows || []).filter(row => row.projectDetail === current.plan.detail_url || (row.kind === 'project-save' && row.detail === current.plan.detail_url));
                const remainingConflict = remaining.find(row => row.conflict);
                if (remainingConflict) {
                    status(remainingConflict.conflict, true);
                    window.relPWA?.open();
                    return false;
                }
                if (window.relOffline.offline || remaining.length) {
                    return await queueOfflineSave(current, token);
                }
            }
            const data = token ? await request(current.plan.save_project_url, {
                method: 'POST', headers: {'X-Project-Sync-Token': token},
            }) : await post(current.plan.save_project_url);
            if (data.plan && active === current) {
                if (editor?.visible) editor.close(true);
                Object.assign(current.plan, data.plan);
                current.refresh?.();
            }
            current.plan.saved_at = data.saved_at;
            applyCloudState(current.plan, data.saved);
            current.plan.project_version = data.saved_at;
            window.planVersions?.remember?.(current.plan);
            if (data.published_plan) window.planVersions?.remember?.(data.published_plan);
            current.plan._queuedOfflineSave = false;
            current.plan._projectDirty = false;
            if (window.relOffline) {
                const user = appState.user?.id;
                (data.published_plan ? Promise.resolve(data.published_plan) : request(current.plan.published_detail_url || current.plan.detail_url))
                    .then(plan => {
                        if (appState.user?.id !== user) return;
                        window.planVersions?.remember?.(plan);
                        keepOnDevice(plan);
                    }).catch(() => {});
            }
            window.dispatchEvent(new CustomEvent('rel-offline-change'));
            if (!navigator.onLine) showOfflineSaveNotice(current.plan.name);
            if (active === current) status(data.saved.cloud_error || cloudMessages[data.saved.cloud_status] || cloudMessages.local, data.saved.cloud_status === 'error');
            return true;
        } catch (error) {
            if (canQueueOffline && window.relOffline.projectUnavailable(error)) {
                try { return await queueOfflineSave(current, token); }
                catch (storageError) { error = storageError; }
            }
            current.plan._saveRequestError = error.message;
            status(error.message, true);
            if (window.workbookEditor?.visible) window.workbookEditor.setStatus(error.message, 'error');
            if (error.status === 409) {
                window.confirmAppAction?.(
                    'Cambios en la nube',
                    `${error.message} Tu copia local se conserva para no sobrescribir el trabajo del otro usuario.`,
                    'Entendido'
                ).catch(() => {});
            }
            return false;
        } finally { saving = false; update(); }
    }
    async function toggleAutoSave(enabled) {
        if (!active || isBusy() || !canToggleAutoSave()) { update(); return false; }
        if (window.relOffline?.offline || !navigator.onLine) {
            status('Conéctate al servidor para cambiar el auto guardado.', true);
            update();
            return false;
        }
        const current = active;
        const targetState = typeof enabled === 'boolean' ? enabled : !current.plan.auto_save;
        if (!targetState && current.plan._queuedOfflineSave) {
            status('Espera a que se sincronicen los cambios pendientes antes de desactivar el auto guardado.', true);
            update();
            return false;
        }
        const editor = window.workbookEditor;
        if (editor?.visible) {
            if (editor.busy) {
                status('Espere a que termine la operación de Excel antes de cambiar el auto guardado.', true);
                update();
                return false;
            }
            editor.commitAll();
            if (editor.hasUnsavedChanges && !(await editor.save())) {
                status('No se pudieron guardar los cambios de la ficha abierta.', true);
                update();
                return false;
            }
        }
        if (window.planDisplay && !(await window.planDisplay.flush())) { update(); return false; }
        if (current.applyArea && !(await current.applyArea())) { update(); return false; }
        saving = true;
        pendingAutoSave = targetState;
        update();
        status(targetState ? 'Activando auto guardado…' : 'Desactivando auto guardado…');
        try {
            const data = await post(current.plan.auto_save_url, { auto_save: targetState });
            if (active !== current || !data.plan) return false;
            if (editor?.visible) editor.close(true);
            editEpoch++;
            pendingAutoSave = null;
            data.plan._liveRevision = null;
            data.plan._projectDirty = Boolean(data.plan.has_pending_changes);
            data.plan._queuedOfflineSave = false;
            swapPlan(current.kind, data.plan);
            if (targetState) {
                window.planVersions?.remember?.(data.plan);
                keepOnDevice(data.plan);
                status('Auto guardado activado. Los cambios se guardan y comparten en tiempo real.');
            } else {
                hideAutoSaveBar();
                if (data.published_plan) {
                    window.planVersions?.remember?.(data.published_plan);
                    keepOnDevice(data.published_plan);
                }
                status('Auto guardado desactivado. Usa «Guardar plano» para publicar cambios.');
            }
            listSaved({ quiet: true }).catch(() => {});
            return true;
        } catch (error) {
            status(error.message, true);
            return false;
        } finally {
            pendingAutoSave = null;
            saving = false;
            update();
        }
    }
    async function receiveChanges() {
        const current = active;
        const plan = current?.plan;
        if (!plan || !plan.auto_save || plan.is_draft || checkingChanges || document.hidden || !navigator.onLine
            || current.isBusy?.() || saving || deleting || plan._queuedOfflineSave
            || window.relOffline?.liveSending || window.planSectors?.editing
            || current.viewer?.pointers?.size || (current.areaPanel && !current.areaPanel.hidden)) return;
        const epoch = editEpoch;
        checkingChanges = true;
        try {
            const baseUrl = plan.live_changes_url || (`/api/projects/${plan.kind}/${plan.id}/changes/`);
            const response = await fetch(`${baseUrl}?since=${encodeURIComponent(plan._liveRevision ?? '')}`, {
                cache: 'no-store', credentials: 'same-origin',
            });
            if (response.status === 404) {
                if (active === current && active.plan === plan && !isBusy() && !window.relOffline?.syncing) {
                    const kind = plan.kind;
                    (kind === 'pdf' ? window.pdfWorkflow : window.planWorkflow).removeDeleted(plan.id);
                    window.planExcel?.reset();
                    status('Este plano fue eliminado de la aplicación.', false, kind);
                }
                return;
            }
            if (!response.ok || response.status === 204) return;
            const data = await response.json();
            if (active?.plan !== plan || editEpoch !== epoch || current.isBusy?.() || saving || deleting
                || plan._queuedOfflineSave || window.relOffline?.liveSending || window.planSectors?.editing) return;
            if (data.plan.auto_save === false) {
                window.planVersions?.remember?.(data.plan);
                if (data.plan.permissions?.can_assign && !window.workbookEditor?.visible) {
                    const nextPlan = await preparePlan(data.plan);
                    if (active !== current || active.plan !== plan) return;
                    swapPlan(current.kind, nextPlan);
                    status('El auto guardado fue desactivado. Usa «Guardar plano» para publicar cambios.');
                } else {
                    const field = plan.kind === 'pdf' ? 'markers' : 'motors';
                    const existing = new Map((plan[field] || []).map(button => [button.id, button]));
                    data.plan[field] = data.plan[field].map(button => Object.assign(existing.get(button.id) || {}, button));
                    Object.assign(plan, data.plan);
                    plan._liveRevision = null;
                    current.refresh?.();
                    update();
                    status('El auto guardado fue desactivado.');
                }
                return;
            }
            const field = plan.kind === 'pdf' ? 'markers' : 'motors';
            const existing = new Map((plan[field] || []).map(button => [button.id, button]));
            data.plan[field] = data.plan[field].map(button => Object.assign(existing.get(button.id) || {}, button));
            Object.assign(plan, data.plan);
            plan._liveRevision = data.revision;
            current.refresh?.();
            update();
            window.workbookEditor?.refreshLive?.(plan);
            window.buttonDetails?.refreshLive?.(plan);
            window.planVersions?.remember?.(plan);
            clearTimeout(plan._keepTimer);
            if (plan.saved_at) plan._keepTimer = setTimeout(() => {
                if (active?.plan === plan && !plan._queuedOfflineSave) keepOnDevice(plan);
            }, 1800);
        } catch (_) {
            // Keep the current view while reconnecting.
        } finally { checkingChanges = false; }
    }
    setInterval(receiveChanges, 850);
    window.addEventListener('online', receiveChanges);
    window.addEventListener('live-plan-synced', async ({detail}) => {
        const plan = active?.plan;
        if (!plan || plan.detail_url !== detail) return;
        if (window.relOffline?.state) {
            const state = await window.relOffline.state();
            plan._queuedOfflineSave = state.rows.some(row => row.projectDetail === detail);
        } else {
            plan._queuedOfflineSave = false;
        }
        editEpoch++;
        if (active) active.plan._liveRevision = null;
        if (!plan._queuedOfflineSave) status('Auto guardado');
        update();
        receiveChanges();
    });

    async function queueOfflineSave(current, token) {
        const fallback = await buildPlanFallback(current);
        await window.relOffline.queueProjectSave(current.plan, token, fallback);
        current.plan._saveRequestError = '';
        current.plan._queuedOfflineSave = true;
        if (active === current) status('Solicitud guardada en este dispositivo · Pendiente de sincronizar');
        if (navigator.onLine) window.relOffline.sync().catch(() => {});
        return true;
    }

    window.addEventListener('offline-project-synced', async ({detail: {row, result, recovered}}) => {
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
            current.plan._queuedOfflineSave = false;
            current.plan._saveRequestError = '';
            current.plan._projectDirty = Boolean(plan.has_pending_changes);
            current.refresh?.();
            status('Plano guardado en la base de datos.');
            update();
        } catch (_) {
            if (active === current) status('Plano guardado en la base de datos. Vuelve a abrirlo para cargarlo.');
        }
    });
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
        // Export is a download, never an implicit Guardar plano.
        download(current.plan.export_project_url);
    }

    async function deletePlan(target = active) {
        if (!target || isBusy() || !canDelete(target.kind, target.plan)) return;
        const { kind, plan } = target;
        if (!(await window.confirmAppAction('Eliminar plano',
            `¿Eliminar «${plan.name}» de la aplicación? Se quitarán sus botones y desaparecerá de Planos guardados.`,
            'Eliminar plano', { danger: true }))) return;
        if (isBusy() || !(await window.workbookEditor.requestClose())) return;
        deleting = true;
        libraryRequestVersion += 1;
        libraryLoading = false;
        update();
        try {
            try { await post(plan.delete_url); }
            catch (error) { if (error.status !== 404) throw error; }
            await removeMatchingDownloads(copy => matchesDevice({ ...plan, kind, plan_id: plan.id }, copy));
            libraryRequestVersion += 1;
            libraryLoading = false;
            if (kind === 'pdf') window.pdfWorkflow.removeDeleted(plan.id);
            else window.planWorkflow.removeDeleted(plan.id);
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
            toggle.setAttribute('aria-expanded', String(!collapsed));
            toggle.setAttribute('aria-label', collapsed ? 'Mostrar listado de botones' : 'Minimizar listado de botones');
            toggle.title = toggle.getAttribute('aria-label');
        }
        toggle.onclick = () => collapse(!list.hidden);
        for (const button of sidebar.querySelectorAll('[data-button-action]')) {
            button.onclick = () => selectedActions?.[button.dataset.buttonAction]?.();
        }
        collapse(false);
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
    }
    byId('absoluteBack').onclick = () => leaveAbsolute();
    document.addEventListener('pointermove', showAbsoluteBack, {passive: true});
    document.addEventListener('pointerdown', showAbsoluteBack, {passive: true});
    document.addEventListener('keydown', showAbsoluteBack);

    async function preparePlan(plan, { resumeDraft = false } = {}) {
        if (!plan) return plan;
        if (plan.workbook_error) {
            const permissions = Object.fromEntries(Object.entries(plan.permissions || {}).map(
                ([action, allowed]) => [action, action === 'can_view' && allowed]));
            return { ...plan, permissions };
        }
        if (resumeDraft && plan.is_draft) return plan;
        const localSource = plan._localSourceFile;
        // Reopening the current session to refresh an assignment keeps its edits.
        // Every other opening (including reload/local restoration) starts from
        // the published object. Never revive an old server-side working copy.
        const current = plan.kind === 'pdf' ? window.pdfWorkflow?.currentPlan : window.planWorkflow?.currentPlan;
        if (plan.auto_save) {
            if (plan.is_draft) plan = await request(plan.published_detail_url || `/api/${plan.kind === 'pdf' ? 'pdf/' : ''}plans/${plan.original_plan_id}/`);
            if (localSource) plan._localSourceFile = localSource;
            return plan;
        }
        if (plan.is_draft && current?.id === plan.id) return plan;
        if (plan.is_draft) plan = await request(plan.published_detail_url || `/api/${plan.kind === 'pdf' ? 'pdf/' : ''}plans/${plan.original_plan_id}/`);
        if (plan.draft_url && plan.permissions?.can_assign && !window.relOffline?.offline) {
            try {
                const result = (await post(plan.draft_url)).plan;
                result._projectDirty = Boolean(result.has_pending_changes);
                plan = result;
            } catch (error) {
                if (!window.relOffline?.projectUnavailable?.(error) || !plan.saved_at) throw error;
            }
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
            if (!localRows.length && !cloudRows.length && !deviceRows.length) container.textContent = 'Cargando planos guardados…';
        }
        libraryLoading = true;
        try {
            const data = await request(`/api/projects/?${parameters}`);
            if (version !== libraryRequestVersion || appState.user?.id !== userId) return;
            const missing = Object.entries(data.availability || {}).filter(([, state]) => state.exists === false);
            if (missing.length && !isBusy() && !window.relOffline?.syncing) {
                const pendingRows = (await window.relOffline?.state().catch(() => null))?.rows || [];
                if (version !== libraryRequestVersion || appState.user?.id !== userId) return;
                for (const [kind, state] of missing) {
                    const workflow = kind === 'pdf' ? window.pdfWorkflow : window.planWorkflow;
                    const currentPlan = workflow?.currentPlan;
                    if (!currentPlan || (currentPlan.original_plan_id || currentPlan.id) !== state.id) continue;
                    if ((!currentPlan.saved_at && !currentPlan.cloud_origin) || currentPlan._queuedOfflineSave || currentPlan._projectDirty ||
                        pendingRows.some(row => row.detail === currentPlan.detail_url || row.projectDetail === currentPlan.detail_url)) continue;
                    workflow.removeDeleted(state.id);
                    window.planExcel?.reset();
                    status('Este plano fue eliminado de la aplicación.', false, kind);
                }
            }
            if (!statusOnly) byId('savedCountBadge').textContent = data.plans.length;
            const currentSaved = data.plans.find(saved => saved.kind === active?.kind && saved.plan_id === (active?.plan.original_plan_id || active?.plan.id));
            if (currentSaved && !saving && (!active.plan.saved_at || Date.parse(currentSaved.date) >= Date.parse(active.plan.saved_at))) {
                const current = active;
                const switchedToLive = currentSaved.auto_save === true && current.plan.auto_save === false;
                if (switchedToLive) {
                    if (!current.plan._projectDirty && !isBusy() && !window.workbookEditor?.visible && !window.planSectors?.editing) {
                        const published = await request(current.plan.published_detail_url || current.plan.detail_url);
                        if (active === current) {
                            swapPlan(current.kind, published);
                            window.planVersions?.remember?.(published);
                            status('Auto guardado activado en este plano.', false, current.kind);
                        }
                        return;
                    }
                    if (current.plan._projectDirty) status('El auto guardado fue activado en este plano. Guarda o reabre el plano para trabajar en tiempo real.', true, current.kind);
                }
                const granted = !current.plan.permissions?.can_assign && currentSaved.permissions?.can_assign;
                const fullEditChanged = current.plan.permissions?.can_change_plan !== currentSaved.permissions?.can_change_plan;
                const sectorScopeChanged = current.plan.permissions?.allowed_sector_id !== currentSaved.permissions?.allowed_sector_id
                    || current.plan.permissions?.can_create_sectors !== currentSaved.permissions?.can_create_sectors;
                if (currentSaved.permissions && !current.plan.workbook_error) {
                    current.plan.permissions = {...currentSaved.permissions};
                    if (!current.plan.auto_save && granted && !current.plan.is_draft) {
                        for (const key of ['can_assign', 'can_save_plan', 'can_save_pdf_plan', 'can_change_plan', 'can_change_pdf_plan', 'can_edit_sectors', 'can_create_sectors']) current.plan.permissions[key] = false;
                        current.plan.permissions.allowed_sector_id = null;
                    }
                    if (fullEditChanged || sectorScopeChanged) {
                        for (const button of current.plan.markers || current.plan.motors) {
                            button.can_edit = current.plan.permissions.can_change_plan;
                        }
                        current.refresh?.();
                    }
                }
                if (!active.plan.saved_at || Date.parse(currentSaved.date) > Date.parse(active.plan.saved_at)) active.plan._saveRequestError = '';
                active.plan.saved_at = currentSaved.date;
                applyCloudState(active.plan, currentSaved);
                if (!active.plan.auto_save && !active.plan._projectDirty && !active.plan._saveRequestError) status(currentSaved.cloud_error || cloudMessages[currentSaved.cloud_status] || cloudMessages.local, currentSaved.cloud_status === 'error');
                update();
                if (!current.plan.auto_save && granted && !current.plan.is_draft && !isBusy() && !window.workbookEditor?.visible) {
                    const recovery = await window.relOffline?.state();
                    const recoveringDraft = recovery?.rows.some(row =>
                        row.draft?.kind === current.kind && row.draft.publishedId === current.plan.id);
                    if (!recoveringDraft) {
                        const published = await request(current.plan.published_detail_url || current.plan.detail_url);
                        if (active === current && !isBusy()) await openPlan(current.kind, published);
                    }
                }
            }
            if (statusOnly || (quiet && !byId('modalSavedPlans').classList.contains('show'))) return;
            localRows = [...data.plans, ...(data.cached || [])];
            renderLibrary();
        } catch (error) {
            // Connection failures never mean a plan was deleted. Keep the last
            // confirmed state until this installation can be reached again.
            if (version === libraryRequestVersion && appState.user?.id === userId && !quiet) {
                if (deviceRows.length) byId('savedPlansFeedback').textContent = 'Se muestran las copias guardadas en este dispositivo.';
                else container.textContent = error.message;
            }
            if (active?.plan.cloud_status === 'pending') { active.plan._cloudPollDelayed = true; renderUploadProgress(); }
        } finally { if (version === libraryRequestVersion) libraryLoading = false; }
    }
    const titleKey = (name) => name.replace(/\.pdf$/i, '').trim().toLocaleLowerCase('es');
    const matchesDevice = (copy, device) => copy.kind === device.kind && (
        copy.plan_id === device.plan_id || (copy.cloud_key && copy.cloud_key === device.cloud_key) ||
        (copy.cloud_origin && copy.cloud_origin === device.cloud_origin)
    );
    const cloudCacheKey = (userId) => userId ? `reloncavi.cloudRows.${userId}` : '';
    const CLOUD_CACHE_TTL_MS = 5 * 60 * 1000;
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
        const sameLocal = (a, b) => (
            (a.cloud_origin && b.cloud_origin && a.cloud_origin === b.cloud_origin) ||
            (a.cloud_key && b.cloud_key && a.cloud_key === b.cloud_key && a.kind === b.kind) ||
            (a.kind === b.kind && a.plan_id != null && a.plan_id === b.plan_id)
        );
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
                entries.push({ name: copy.name, cloud: null, copies: [copy] });
            }
        }
        for (const device of deviceRows) {
            const match = entries.find(({ cloud, copies, device: existingDevice }) =>
                (existingDevice && matchesDevice(existingDevice, device)) ||
                copies.some(copy => matchesDevice(copy, device)) ||
                (cloud && device.kind === 'pdf' && (
                    (device.cloud_origin && device.cloud_origin === cloud.id) ||
                    (device.cloud_key && cloud.cloud_key && device.cloud_key === cloud.cloud_key)
                ))
            );
            if (match) {
                if (!match.device) match.device = device;
            } else if (!ownHistory) {
                entries.push({ name: device.name, cloud: null, copies: [], device });
            }
        }
        const filter = byId('savedDeviceFilter').value;
        const order = byId('savedCloudOrder').value;
        const day = byId('savedCloudDate').value;
        const localDate = new Intl.DateTimeFormat('sv-SE', { year: 'numeric', month: '2-digit', day: '2-digit' });
        const date = entry => Date.parse(entry.cloud?.date || entry.copies[0]?.date || entry.device?.date || '') || 0;
        return entries.filter(entry => (filter === 'all' || Boolean(entry.device) === (filter === 'local')) &&
            (!day || (entry.cloud?.date && Number.isFinite(Date.parse(entry.cloud.date)) && localDate.format(new Date(entry.cloud.date)) === day)))
            .sort((a, b) => (order === 'device' ? Number(Boolean(b.device)) - Number(Boolean(a.device)) : 0) ||
                (order === 'oldest' ? date(a) - date(b) : date(b) - date(a)));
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
        const rows = libraryRows();
        const offline = window.relOffline?.offline;
        const signature = JSON.stringify([rows, offline]);
        if (signature === librarySignature) return;
        librarySignature = signature;
        const container = byId('savedPlansContainer');
        container.replaceChildren();
        if (!rows.length) container.textContent = 'No hay planos para mostrar con estos filtros.';
        for (const entry of rows) {
            const { copies, cloud, name, device } = entry;
            const local = copies[0];
            const kind = local?.kind || device?.kind || 'pdf';
            const row = document.createElement('div');
            row.className = 'list-group-item saved-plan-row rounded-3';
            const open = document.createElement('button');
            open.type = 'button';
            open.className = 'btn text-start flex-grow-1 text-break';
            const title = document.createElement('span');
            title.textContent = name;
            const badge = document.createElement('small');
            badge.className = 'project-kind-badge';
            badge.textContent = [kind.toUpperCase(), device ? 'Guardado en este dispositivo' : 'Sin copia en este dispositivo',
                local?.auto_save && 'Auto guardado',
                local?.cloud_status === 'pending' ? 'Subiendo a la nube…' : cloud && 'En la nube',
                local?.cloud_status === 'partial' && 'Confirmación pendiente',
                local?.cloud_status === 'uploaded' && 'Archivos en la nube · Confirmando registro',
                (cloud?.date || local?.date) && new Date(cloud?.date || local.date).toLocaleString('es-CL')].filter(Boolean).join(' · ');
            open.append(title, badge);
            open.addEventListener('click', () => openLibraryEntry(entry, !local && !device));
            row.append(open);
            if (cloud && (local || device) && !offline) row.append(libraryAction('Abrir versión de la nube', 'bi-cloud-arrow-down', 'primary', () => openLibraryEntry(entry, true)));
            if (local?.export_url && !offline && local.permissions?.can_export !== false) row.append(libraryAction('Exportar proyecto', 'bi-download', 'primary', () => download(local.export_url)));
            if (device) {
                row.append(libraryAction('Quitar copia de este dispositivo', 'bi-x-circle', 'secondary', () => removeDeviceCopy(device)));
            }
            if (!offline && copies.length && copies.every(copy => copy.clear_url)) {
                const clear = libraryAction('Quitar copia de esta instalación local', 'bi-pc-display', 'secondary', () => removeLibraryEntry(entry, true));
                clear.dataset.deletePlan = local.plan_id;
                row.append(clear);
            }
            if (!offline && (local ? canDelete(kind, local) : appState.user?.permissions?.can_administer) && (cloud?.delete_url || local?.delete_url)) {
                const remove = libraryAction('Eliminar proyecto completo', 'bi-trash', 'danger', () => removeLibraryEntry(entry, false));
                remove.dataset.deletePlan = local?.plan_id || cloud.id;
                row.append(remove);
            }
            container.append(row);
        }
        update();
    }
    async function readDeviceRows() {
        const user = appState.user?.id;
        const rows = await window.relOffline?.downloadedPlans().catch(() => []);
        if (user !== appState.user?.id || !byId('modalSavedPlans').classList.contains('show')) return;
        deviceRows = rows || [];
        renderLibrary();
    }
    async function removeMatchingDownloads(match) {
        const rows = await window.relOffline?.downloadedPlans().catch(() => []);
        for (const copy of (rows || []).filter(match)) {
            await window.relOffline.clearDownloadedPlan(copy).catch(() => {});
        }
    }
    function keepOnDevice(plan, source) {
        if (plan.is_draft || plan.has_pending_changes || plan._projectDirty) return;
        window.relOffline?.keepPlan(plan, source).catch(error => {
            if (active?.plan.kind === plan.kind && active.plan.id === plan.id && !active.plan._projectDirty) {
                status(`No se pudo conservar una copia en este dispositivo. ${error.message}`, true, plan.kind);
            }
        });
    }
    async function removeDeviceCopy(device) {
        if (cloudOpening || deleting) return;
        if (!(await window.confirmAppAction('Quitar copia del dispositivo',
            'Se liberará el espacio de esta copia. El plano de la nube y tus borradores se conservan.',
            'Quitar copia'))) return;
        try {
            await window.relOffline.clearDownloadedPlan(device);
            byId('savedPlansFeedback').textContent = 'Copia retirada de este dispositivo.';
        } catch (error) { byId('savedPlansFeedback').textContent = error.message; }
    }
    async function openLibraryEntry(entry, remote) {
        if (isBusy() || cloudOpening || !(await window.workbookEditor.requestClose())) return;
        const user = appState.user?.id;
        const local = (window.relOffline?.offline && entry.device) || entry.copies[0] || entry.device;
        const feedback = byId('savedPlansFeedback');
        cloudOpening = true;
        feedback.textContent = remote ? 'Abriendo el plano, sus hojas y botones…' : 'Abriendo el plano…';
        try {
            let result;
            if (remote) result = await post(entry.cloud.open_url);
            else {
                try { result = { plan: await request(local.detail_url) }; }
                catch (error) {
                    if (error.status !== 404 || !entry.cloud) throw error;
                    result = await post(entry.cloud.open_url);
                    remote = true;
                }
            }
            if (appState.user?.id !== user) return;
            exitFullscreen();
            const opened = await openPlan(result.plan.kind, result.plan, {versionChecked: remote});
            if (opened === false) return;
            modalSavedPlans.hide();
            if (remote) status(result.warning || 'Plano y Excel abiertos desde la nube.', Boolean(result.warning));
        } catch (error) {
            feedback.textContent = error.message;
            if (error.status === 404) await listSaved({quiet: true});
        } finally { cloudOpening = false; }
    }
    async function removeLibraryEntry(entry, localOnly) {
        if (isBusy() || cloudOpening) return;
        const { cloud, copies, name } = entry;
        if (!localOnly && !cloud) return deletePlan({ kind: copies[0].kind, plan: { ...copies[0], id: copies[0].plan_id } });
        const message = localOnly ? `¿Quitar «${name}» de esta instalación local? ${cloud ? 'La copia en la nube seguirá disponible.' : 'Se quitará el registro guardado en esta instalación.'}` :
            `¿Eliminar «${name}» de todos los equipos? Se retirarán el PDF y el Excel de la nube y su registro de la base de datos.`;
        const action = localOnly ? 'Quitar copia de la instalación' : 'Eliminar plano';
        if (!(await window.confirmAppAction(action, message, action, { danger: true }))) return;
        if (isBusy() || cloudOpening || !(await window.workbookEditor.requestClose())) return;
        deleting = true;
        update();
        try {
            if (localOnly) {
                for (const copy of copies) {
                    await post(copy.clear_url);
                    (copy.kind === 'pdf' ? window.pdfWorkflow : window.planWorkflow).removeDeleted(copy.plan_id);
                }
            } else {
                const result = await post(cloud.delete_url);
                for (const id of result.local_ids || []) window.pdfWorkflow.removeDeleted(id);
                cloudRows = cloudRows.filter(item => item.id !== cloud.id);
                writeCachedCloudRows(appState.user?.id, cloudRows);
                await removeMatchingDownloads(device => device.kind === 'pdf' &&
                    (device.cloud_origin === cloud.id || (cloud.cloud_key && device.cloud_key === cloud.cloud_key) ||
                        copies.some(copy => matchesDevice(copy, device))));
            }
        } catch (error) { byId('savedPlansFeedback').textContent = error.message; }
        finally {
            deleting = false;
            update();
            await listSaved({ quiet: true });
            if (!localOnly) await showCloudProjects({ quiet: true });
        }
    }
    function showSaved({ mine = false } = {}) {
        ownHistory = mine && Boolean(appState.user?.permissions?.can_history);
        libraryRequestVersion++;
        cloudRequestVersion++;
        localRows = []; cloudRows = []; deviceRows = []; librarySignature = null;
        byId('savedDeviceFilter').value = 'all';
        byId('savedCloudDate').value = '';
        byId('modalSavedPlans').querySelector('.modal-title').textContent = ownHistory ? 'Historial de mis planos' : 'Planos guardados';
        byId('cloudProjectsStatus').textContent = '';
        for (const id of ['savedDeviceFilter', 'savedCloudDate', 'btnCloudProjects']) {
            byId(id).closest('.col-6').hidden = ownHistory;
        }
        modalSavedPlans.show();
        if (!ownHistory && navigator.onLine) {
            const cachedCloud = readCachedCloudRows(appState.user?.id);
            if (cachedCloud?.length) {
                cloudRows = cachedCloud;
                renderLibrary();
            }
        }
        if (navigator.onLine) {
            listSaved();
            if (!ownHistory) showCloudProjects({ quiet: cloudRows.length > 0 });
        }
    }
    async function showCloudProjects({ quiet = false, force = false } = {}) {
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
            const { plans } = await request(force ? '/api/projects/cloud/?refresh=1' : '/api/projects/cloud/');
            if (appState.user?.id !== user || version !== cloudRequestVersion) return;
            cloudRows = plans;
            writeCachedCloudRows(user, plans);
            feedback.textContent = '';
            renderLibrary();
        } catch (error) {
            if (appState.user?.id === user && version === cloudRequestVersion) feedback.textContent = error.message;
        } finally {
            cloudLoading = false;
            control.disabled = false;
            if (version !== cloudRequestVersion && appState.user?.id === user && byId('modalSavedPlans').classList.contains('show')) showCloudProjects({ quiet, force });
        }
    }
    byId('btnCloudProjects').addEventListener('click', () => showCloudProjects({ force: true }));
    for (const id of ['btnMyPlans', 'menuItemMyPlans']) byId(id)?.addEventListener('click', event => {
        event.preventDefault(); showSaved({ mine: true });
    });
    for (const id of ['savedDeviceFilter', 'savedCloudOrder', 'savedCloudDate']) byId(id).addEventListener('change', renderLibrary);
    window.addEventListener('pwa-downloads-changed', readDeviceRows);
    window.addEventListener('offline', readDeviceRows);
    byId('modalSavedPlans').addEventListener('shown.bs.modal', readDeviceRows);
    byId('modalSavedPlans').addEventListener('hidden.bs.modal', () => {
        ownHistory = false;
        libraryRequestVersion++;
        cloudRequestVersion++;
        cloudRows = [];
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
        if (showingLibrary && refreshCloud && Date.now() - cloudCheckedAt > 15000) showCloudProjects({ quiet: true });
    }
    window.addEventListener('focus', () => synchronize(true));
    window.addEventListener('pageshow', () => synchronize(true));
    window.addEventListener('online', () => synchronize(true));
    window.addEventListener('beforeunload', event => {
        if (saving || (!active?.plan.auto_save && active?.plan._projectDirty)) {
            event.preventDefault();
            event.returnValue = '';
        }
    });
    document.addEventListener('visibilitychange', () => { if (!document.hidden) synchronize(true); });
    setInterval(() => {
        const pending = ['pending', 'uploaded', 'partial'].includes(active?.plan.cloud_status);
        const interval = pending ? 2000 : window.planosNative ? 45000 : 15000;
        if (Date.now() - localCheckedAt >= interval) synchronize();
    }, 1000);
    async function openPlan(kind, plan, options) {
        if (kind === 'pdf') return window.pdfWorkflow.open(plan, options);
        return window.planWorkflow.open(plan, options);
    }

    const PICKER_CONTEXT_KEY = 'planos.android.pickerContext';
    let pickerRestoreInProgress = false;
    function base64ToFile(meta) {
        if (!meta?.base64) return null;
        const binary = atob(meta.base64);
        const bytes = new Uint8Array(binary.length);
        for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
        return new File([bytes], meta.name || 'archivo.xlsx', { type: meta.mime || 'application/octet-stream' });
    }
    async function restoreAfterPicker() {
        if (pickerRestoreInProgress || !appState.user?.id) return false;
        let raw;
        try { raw = localStorage.getItem(PICKER_CONTEXT_KEY); } catch (_) { return false; }
        if (!raw) return false;
        let context;
        try { context = JSON.parse(raw); } catch (_) {
            try { localStorage.removeItem(PICKER_CONTEXT_KEY); } catch (_) {}
            return false;
        }
        if (!context || context.userId !== appState.user.id || Date.now() - Number(context.savedAt || 0) > 600_000) {
            try { localStorage.removeItem(PICKER_CONTEXT_KEY); } catch (_) {}
            return false;
        }
        pickerRestoreInProgress = true;
        try {
            let nativeResult = null;
            if (window.planosNative) {
                nativeResult = await window.planosNative.bridge('consume-picked-file').catch(() => null);
            }
            const shouldRestore = Boolean(nativeResult?.recreated || nativeResult?.file || (!active && Date.now() - Number(context.savedAt || 0) < 120_000));
            if (!shouldRestore) return false;
            try { localStorage.removeItem(PICKER_CONTEXT_KEY); } catch (_) {}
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
            const file = nativeResult?.cancelled ? null : base64ToFile(nativeResult?.file);
            if (!nativeResult?.cancelled && window.planExcel?.restorePicker) {
                await window.planExcel.restorePicker(context, file);
            }
            return true;
        } catch (error) {
            status(error.message || 'No se pudo recuperar el archivo seleccionado.', true);
            return false;
        } finally { pickerRestoreInProgress = false; }
    }
    window.addEventListener('planos-picked-file-ready', () => { restoreAfterPicker(); });

    async function openDeviceDraft(kind, detailUrl) {
        if (isBusy() || window.planSectors?.editing) {
            throw new Error('Termina la edición del plano abierto antes de continuar.');
        }
        if (!(await window.workbookEditor.requestClose())) return false;
        const user = appState.user?.id;
        const plan = await request(detailUrl);
        if (appState.user?.id !== user) return false;
        return openPlan(kind, plan);
    }

    async function resumeOfflineDraft(draft) {
        if (isBusy()) throw new Error('Espera a que termine la operación del plano y vuelve a intentar.');
        if (window.planSectors?.editing) throw new Error('Termina la edición del sector abierto antes de continuar.');
        if (!(await window.workbookEditor.requestClose())) return false;
        if (active?.plan.detail_url !== draft.detail && active?.plan._projectDirty &&
            !(await window.confirmAppAction('Cambiar de plano',
                'El plano abierto tiene cambios sin publicar. Guarda esos cambios antes de cambiar si quieres publicarlos.',
                'Continuar edición'))) return false;
        await window.relOffline.sync();
        const plan = await request(draft.detail);
        if (!plan.is_draft || plan.draft_version !== draft.version || !plan.permissions?.can_assign) {
            throw new Error('El borrador cambió o ya no está disponible. Puedes exportar los cambios desde este dispositivo.');
        }
        plan._projectDirty = true;
        return openPlan(plan.kind, plan, { resumeDraft: true });
    }

    byId('btnPlanFullscreenMenu').addEventListener('click', () => setMenu(fullMenu.hidden));
    byId('btnExitPlanFullscreen').addEventListener('click', exitFullscreen);
    byId('fullscreenSavePlan').addEventListener('click', saveActive);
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
        } else if (action === 'assign-listing') configureListing();
        else if (action === 'saved-motors') window.pieceLibrary?.chooseForTarget();
        else if (action === 'open-listing') openListing();
        else if (action === 'save') saveActive();
        else if (action === 'toggle-auto-save') toggleAutoSave();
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
        if (event.key !== 'Escape' || !full || window.workbookEditor.visible || window.planSectors?.editing || window.planSectors?.selecting || !byId('pdfMarkerDialog').hidden || document.querySelector('.modal.show, dialog[open]')) return;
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
        byId(`btn${prefix}SavePlan`).addEventListener('click', saveActive);
        byId(`${prefix === 'Pdf' ? 'pdf' : 'cad'}AutoSaveToggle`).addEventListener('change', event => toggleAutoSave(event.target.checked));
        byId(`btnDelete${prefix}Plan`).addEventListener('click', () => deletePlan());
        byId(`btn${prefix}ExportProject`).addEventListener('click', exportActive);
        byId(`btn${prefix}AssignListing`).addEventListener('click', configureListing);
        byId(`btn${prefix}OpenListing`).addEventListener('click', openListing);
    }
    byId('btnSavedPlans').addEventListener('click', showSaved);
    byId('btnImportProject').addEventListener('click', () => byId('projectFileInput').click());
    byId('projectFileInput').addEventListener('change', async (event) => {
        const file = event.target.files[0];
        event.target.value = '';
        if (!file) return;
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
            if (data.kind === 'pdf' && !navigator.onLine && active?.plan.id === data.plan.id && canSave()) {
                await saveActive();
            } else {
                status(data.plan.auto_save ? 'Proyecto importado con sus botones y archivos. Auto guardado activo.' : 'Proyecto guardado como borrador local. Pulsa Guardar plano para publicarlo.');
            }
        } catch (error) { byId('pdfError').textContent = error.message; byId('pdfError').hidden = false; }
        finally { byId('btnImportProject').disabled = false; }
    });
    document.addEventListener('workbook:saved', dirty);
    window.projectWorkspace = {
        get active() { return active; }, get full() { return full; }, get absolute() { return absolute; }, get selected() { return selectedActions; },
        preparePlan, trackAutoSaveUpload, resumeOfflineDraft, openDeviceDraft, restoreAfterPicker,
        activate, deactivate, selection, dirty, update, saveActive, toggleAutoSave, exportActive, listSaved, showSaved, exitFullscreen, deletePlan, modeChanged, keepOnDevice,
        reportStatus(message, error = false) { status(message, error); },
        reportError(message) { status(message, true); },
        reset() {
            hideAutoSaveBar();
            permissionDialog.close();
            libraryRequestVersion += 1;
            libraryLoading = false;
            localRows = []; cloudRows = []; deviceRows = []; librarySignature = null;
            exitFullscreen(); active = null; selection(null); window.planExcel?.reset(); update();
        },
    };
})();
