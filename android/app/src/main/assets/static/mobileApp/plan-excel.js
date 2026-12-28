/* A drawing owns one workbook. Buttons and listings select its worksheets. */
(() => {
    const byId = (id) => document.getElementById(id);
    const maintenanceFields = window.buttonMaintenanceForm;
    const { buttonUploadAccept, normalizeButtonUpload } = window.workbookFields;
    let epoch = 0, bookTarget = null, assignment = null, listingTarget = null;
    let maintenanceAssignmentCache = { userId: null, data: null, at: 0 };
    const PICKER_CONTEXT_KEY = 'planos.android.pickerContext';
    const active = () => window.projectWorkspace?.active;
    function startPreStage(draft, file) {
        if (!draft || !file) {
            if (draft) {
                draft.staged = null;
                draft.stagedKey = '';
            }
            return null;
        }
        const key = `${file.name}:${file.size}:${file.lastModified}`;
        if (draft.staged && draft.stagedKey === key) return draft.staged;
        const promise = (async () => {
            const upload = await normalizeButtonUpload(file);
            const form = new FormData();
            form.append('file', upload, upload.name);
            const response = await fetch('/api/pdf/workbooks/stage-upload/', {
                method: 'POST',
                credentials: 'same-origin',
                cache: 'no-store',
                headers: { 'X-CSRFToken': typeof csrfToken === 'function' ? csrfToken() : '' },
                body: form,
            });
            const data = await response.json().catch(() => ({}));
            if (!response.ok) {
                if (response.status === 401) window.appAuth?.expire();
                const error = new Error(data.error || 'No se pudo preparar el archivo Excel.');
                error.status = response.status;
                throw error;
            }
            return data;
        })();
        draft.stagedKey = key;
        draft.staged = promise;
        promise.catch(() => {});
        return promise;
    }
    function savePickerContext(pickerKind, extra = {}) {
        const current = active();
        if (!current?.plan || !appState.user?.id) return;
        try {
            const buttons = current.kind === 'pdf' ? current.plan.markers : current.plan.motors;
            const selectedMarker = buttons?.find(item => item.id === extra.markerId) || null;
            localStorage.setItem(PICKER_CONTEXT_KEY, JSON.stringify({
                userId: appState.user.id,
                kind: current.kind,
                planId: current.plan.id,
                detailUrl: current.plan.detail_url,
                publishedDetailUrl: current.plan.published_detail_url || '',
                isDraft: Boolean(current.plan.is_draft),
                page: Number(current.viewer?.pageNumber || 1),
                fullscreen: Boolean(window.projectWorkspace?.full),
                selectedMarkerId: extra.markerId ?? window.projectWorkspace?.selected?.buttonId ?? null,
                pickerKind,
                savedAt: Date.now(),
                ...extra,
            }));
        } catch (_) {}
    }
    function clearPickerContext() {
        try { localStorage.removeItem(PICKER_CONTEXT_KEY); } catch (_) {}
    }
    function readNewButtonForm() {
        return {
            sector: byId('newButtonSector').value,
            category: byId('newButtonCategory').value,
            name: byId('newButtonName').value,
            color: byId('newButtonColor').value,
            descriptionEnabled: byId('newButtonDescriptionEnabled').checked,
            descriptions: [...byId('newButtonDescriptions').children].map(row => ({
                key: row.querySelector('input')?.value || '',
                value: row.querySelector('textarea')?.value || '',
            })),
            origin: byId('newButtonOrigin').value,
            sheet: byId('newButtonSheet').value,
            piece: byId('newButtonPiece').value,
            maintenance: newButtonMaintenance.readDraft?.() || null,
            maintenance_assignment: newButtonAssignment.readDraft?.() || null,
        };
    }
    function modal(id, title, body) {
        const element = document.createElement('div');
        element.className = 'modal fade';
        element.id = id;
        element.tabIndex = -1;
        element.setAttribute('aria-labelledby', id + 'Title');
        element.innerHTML = `<div class="modal-dialog modal-dialog-centered"><div class="modal-content">
          <div class="modal-header"><h2 class="modal-title fs-5" id="${id}Title">${title}</h2><button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Cerrar"></button></div>
          <div class="modal-body">${body}<p class="excel-manager-status small mt-3 mb-0" role="status" aria-live="polite"></p></div></div></div>`;
        document.body.append(element);
        const result = { element, controller: new bootstrap.Modal(element), ready: Promise.resolve() };
        element.addEventListener('show.bs.modal', () => { result.ready = new Promise(resolve => element.addEventListener('shown.bs.modal', resolve, { once: true })); });
        return result;
    }
    const bookModal = modal('excelBookManager', 'Excel del plano', `
        <p id="planWorkbookName" class="small text-secondary text-break"></p>
        <div class="excel-choice-actions">
          <button type="button" id="btnPlanExcelTemplate" class="btn btn-outline-success"><i class="bi bi-file-earmark-plus" aria-hidden="true"></i> Formato vacío</button>
          <button type="button" id="btnPlanExcelImport" class="btn btn-success"><i class="bi bi-folder2-open" aria-hidden="true"></i> Importar Excel completo</button>
        </div>
        <input type="file" id="planWorkbookInput" accept=".xlsx" hidden>
        <p class="small text-muted mt-2">Puedes elegir una hoja como listado desde «Añadir listado».</p>
        <a id="downloadPlanWorkbook" class="btn btn-outline-secondary w-100" download>Exportar Excel completo</a>`);
    const sheetModal = modal('excelSheetAssignment', 'Configurar botón', `
        <p id="sheetAssignmentName" class="small fw-semibold text-break"></p>
        <div class="d-flex flex-wrap gap-2 mb-3">
          <button type="button" id="btnButtonNameOptions" class="btn btn-outline-secondary btn-sm">Cambiar nombre</button>
          <button type="button" id="btnButtonAppearanceOptions" class="btn btn-outline-secondary btn-sm">Apariencia</button>
          <button type="button" id="btnButtonMaintenanceOptions" class="btn btn-outline-secondary btn-sm">Mantención</button>
          <button type="button" id="btnCopyPlanButton" class="btn btn-outline-primary btn-sm">Copiar botón</button>
        </div>
        <div id="buttonSectorOptions" class="mb-3" hidden>
          <label class="form-label" for="buttonSector">Sector</label>
          <div class="input-group">
            <select id="buttonSector" class="form-select"></select>
            <button type="button" id="btnChangeButtonSector" class="btn btn-outline-success">Cambiar sector</button>
          </div>
        </div>
        <div class="border rounded p-2 mb-3">
          <div class="form-check form-switch mb-2">
            <input type="checkbox" class="form-check-input" id="sheetButtonDescriptionEnabled">
            <label class="form-check-label" for="sheetButtonDescriptionEnabled">Mostrar descripción (opcional)</label>
          </div>
          <button type="button" id="btnButtonDetailsOptions" class="btn btn-outline-secondary btn-sm">Editar descripciones</button>
        </div>
        <label class="form-label small" for="sheetButtonCategory">Categoría del botón</label>
        <div class="input-group mb-3">
          <select id="sheetButtonCategory" class="form-select"></select>
          <button type="button" id="btnSaveButtonCategory" class="btn btn-outline-success">Guardar categoría</button>
        </div>
        <div id="sheetCategoryMaintenanceFields" hidden>${maintenanceFields.fields('sheetCategory')}</div>
        <label class="form-label small" for="planMotorSheet">Hoja del Excel del plano</label>
        <select id="planMotorSheet" class="form-select mb-2"></select>
        <button type="button" id="btnAssignWorkbookSheet" class="btn btn-success w-100 mb-3">Vincular hoja</button>
        <div class="excel-choice-actions">
          <button type="button" id="btnAssignBlankSheet" class="btn btn-outline-success">Ficha vacía</button>
          <button type="button" id="btnAssignSavedMotorSheet" class="btn btn-outline-success">Pieza guardada</button>
          <button type="button" id="btnAssignmentImportWorkbook" class="btn btn-outline-secondary">Importar archivo</button>
        </div>
        <input type="file" id="buttonWorkbookInput" accept="${buttonUploadAccept}" hidden>
        <div id="buttonWorkbookImport" class="border rounded-2 p-2 mt-3" hidden>
          <p id="buttonWorkbookFilename" class="small fw-semibold text-break mb-2"></p>
          <label class="form-label small" for="buttonWorkbookSheet">Hoja del archivo importado</label>
          <select id="buttonWorkbookSheet" class="form-select mb-2"></select>
          <div class="table-responsive mb-2" style="max-height: 10rem">
            <table class="table table-sm table-bordered small mb-0" aria-label="Vista previa de la hoja elegida">
              <tbody id="buttonWorkbookPreview"></tbody>
            </table>
          </div>
          <button type="button" id="btnConfirmButtonWorkbook" class="btn btn-success">Incorporar y vincular hoja</button>
        </div>
        <p id="sharedMotorSheetHint" class="small text-muted mt-2"></p>
        `);
    const listingsModal = modal('excelListingManager', 'Listados del plano', `
        <div id="planListingsRows" class="excel-listing-rows mb-3"></div>
        <form id="planListingRename" class="border rounded p-3 mb-3" hidden>
          <label class="form-label" for="planListingName">Nombre del listado</label>
          <input id="planListingName" class="form-control mb-2" maxlength="31" required aria-describedby="planListingNameHelp">
          <p id="planListingNameHelp" class="small text-muted">Hasta 31 caracteres. El nombre también se usará en la hoja de Excel.</p>
          <div class="d-flex flex-wrap gap-2">
            <button type="submit" class="btn btn-success">Guardar nombre</button>
            <button type="button" id="btnCancelListingRename" class="btn btn-outline-secondary">Cancelar</button>
          </div>
        </form>
        <button type="button" id="btnAddPlanListing" class="btn btn-success mb-3">Añadir listado</button>
        <div id="planListingOptions" class="mb-3" hidden>
          <p class="small fw-semibold mb-2">Origen del listado</p>
          <div class="excel-choice-actions">
            <button type="button" id="btnDefaultPlanListing" class="btn btn-outline-success">Formato predeterminado</button>
            <button type="button" id="btnImportPlanListing" class="btn btn-success">Importar Excel o CSV</button>
          </div>
          <input type="file" id="planListingFileInput" accept=".xlsx,.csv" hidden>
          <div id="planListingImport" class="mt-3" hidden>
            <label class="form-label small" for="planListingSourceSheet">Hoja que se añadirá como listado</label>
            <select id="planListingSourceSheet" class="form-select mb-2"></select>
            <button type="button" id="btnConfirmPlanListing" class="btn btn-success">Añadir hoja</button>
          </div>
        </div>
        <label class="form-label small" for="planAdditionalListingSheet">Otra hoja del libro como listado</label>
        <div class="input-group mb-3"><select id="planAdditionalListingSheet" class="form-select"></select><button type="button" id="btnAddExistingListing" class="btn btn-outline-success">Agregar hoja</button></div>
        <label class="form-label small" for="planPrimaryListingSheet">Hoja del listado original</label>
        <div class="input-group"><select id="planPrimaryListingSheet" class="form-select"></select><button type="button" id="btnChangePrimaryListing" class="btn btn-outline-secondary">Cambiar</button></div>`);
    const newButtonModal = modal('newPlanButton', 'Añadir botón', `
        <div id="newButtonSectorOptions" class="mb-3" hidden>
          <label class="form-label" for="newButtonSector">Sector</label>
          <select id="newButtonSector" class="form-select"></select>
        </div>
        <div id="newButtonOptions">
        <label class="form-label" for="newButtonCategory">Categoría</label>
        <select id="newButtonCategory" class="form-select mb-3" required></select>
        <label class="form-label" for="newButtonName">Nombre <small class="text-muted">(opcional)</small></label>
        <input id="newButtonName" class="form-control mb-3" maxlength="120" placeholder="Se usará el número del botón">
        <label class="form-label" for="newButtonColor">Color del botón</label>
        <div class="new-button-color-row mb-2">
          <input type="color" id="newButtonColor" class="form-control form-control-color" value="${defaultPlanButtonColor}">
          <button type="button" id="btnPickButtonColor" class="btn btn-outline-primary btn-sm">
            <i class="bi bi-eyedropper" aria-hidden="true"></i> Copiar color del plano
          </button>
        </div>
        <div id="newButtonCopiedColorsWrap" class="new-button-copied-colors mb-3" hidden>
          <span class="small text-muted d-block mb-1">Colores copiados en este plano</span>
          <div id="newButtonCopiedColors" class="new-button-color-swatches" role="group" aria-label="Colores copiados del plano"></div>
        </div>
        <div class="form-check form-switch mb-2">
          <input type="checkbox" class="form-check-input" id="newButtonDescriptionEnabled">
          <label class="form-check-label" for="newButtonDescriptionEnabled">Añadir descripción al botón</label>
        </div>
        <div id="newButtonDescriptionOptions" class="border rounded p-2 mb-3" hidden>
          <div id="newButtonDescriptions"></div>
          <button type="button" id="btnNewButtonAddDescription" class="btn btn-outline-secondary btn-sm">Añadir campo</button>
        </div>
        <label class="form-label" for="newButtonOrigin">Origen de la ficha Excel</label>
        <select id="newButtonOrigin" class="form-select mb-3">
          <option value="blank">Formato predeterminado vacío</option>
          <option value="upload">Importar Excel o CSV</option>
          <option value="sheet">Hoja del Excel del plano</option>
          <option value="piece">Pieza guardada</option>
        </select>
        <div id="newButtonUploadOptions" class="mb-3" hidden>
          <label for="newButtonFile" class="form-label">Archivo Excel, OpenDocument o CSV</label>
          <input type="file" id="newButtonFile" class="form-control" accept="${buttonUploadAccept}">
        </div>
        <div id="newButtonSheetOptions" class="mb-3" hidden>
          <label for="newButtonSheet" class="form-label">Hoja del plano</label>
          <select id="newButtonSheet" class="form-select"></select>
        </div>
        <div id="newButtonPieceOptions" class="mb-3" hidden>
          <label for="newButtonPiece" class="form-label">Pieza guardada</label>
          <select id="newButtonPiece" class="form-select"></select>
        </div>
        </div>
        ${maintenanceFields.fields('newButton')}
        ${maintenanceFields.assignmentFields('newButton')}
        <p class="small text-muted">Configura el botón aquí y después toca su posición en el plano.</p>
        <button type="button" id="btnConfirmNewButton" class="btn btn-success w-100">Colocar botón en el plano</button>`);
    newButtonModal.element.querySelector('.modal-dialog').classList.add('modal-dialog-scrollable');
    const newButtonHeader = newButtonModal.element.querySelector('.modal-header');
    const newButtonClose = newButtonHeader.querySelector('.btn-close');
    const headerActions = document.createElement('div');
    headerActions.className = 'modal-header-actions';
    const minimizeBtn = document.createElement('button');
    minimizeBtn.type = 'button';
    minimizeBtn.id = 'btnMinimizeNewButton';
    minimizeBtn.className = 'btn-modal-minimize';
    minimizeBtn.title = 'Minimizar sin perder los datos';
    minimizeBtn.setAttribute('aria-label', 'Minimizar');
    minimizeBtn.innerHTML = '<i class="bi bi-dash-lg" aria-hidden="true"></i>';
    headerActions.append(minimizeBtn);
    newButtonClose.before(headerActions);
    headerActions.append(newButtonClose);
    const resumePill = document.createElement('div');
    resumePill.id = 'newButtonResumePill';
    resumePill.className = 'new-button-resume-pill';
    resumePill.hidden = true;
    resumePill.innerHTML = `<button type="button" id="btnResumeNewButton" class="new-button-resume-action">
        <span class="new-button-resume-dot" aria-hidden="true"></span>
        <span>Continuar creando botón</span>
      </button>
      <button type="button" id="btnDiscardMinimizedButton" class="new-button-resume-discard" aria-label="Descartar creación de botón" title="Descartar">×</button>`;
    document.body.append(resumePill);
    const colorPickBanner = document.createElement('div');
    colorPickBanner.id = 'colorPickBanner';
    colorPickBanner.className = 'color-pick-banner';
    colorPickBanner.setAttribute('role', 'status');
    colorPickBanner.setAttribute('aria-live', 'polite');
    colorPickBanner.hidden = true;
    colorPickBanner.innerHTML = `<span class="color-pick-banner-text"><i class="bi bi-eyedropper" aria-hidden="true"></i><span>Toca un botón del plano para copiar su color</span></span>
      <button type="button" id="btnCancelColorPick" class="btn btn-outline-secondary btn-sm">Cancelar</button>`;
    document.body.append(colorPickBanner);
    sheetModal.element.querySelector('.modal-dialog').classList.add('modal-dialog-scrollable');
    const newButtonMaintenance = maintenanceFields.connect('newButton');
    const newButtonAssignment = maintenanceFields.connectAssignment('newButton');
    const sheetCategoryMaintenance = maintenanceFields.connect('sheetCategory');
    listingsModal.element.querySelector('.modal-dialog').classList.add('modal-dialog-scrollable');
    let newButton = null;
    let minimizedDraft = null;
    let colorPickState = null;
    let draftAssignmentReady = false;
    const copiedColorsByPlan = new Map();
    const MAX_COPIED_COLORS = 32;

    function normalizeHexColor(raw) {
        const value = String(raw || '').trim().toLowerCase();
        if (/^#[0-9a-f]{6}$/.test(value)) return value;
        const fallback = String(defaultPlanButtonColor || '#2563eb').trim().toLowerCase();
        return /^#[0-9a-f]{6}$/.test(fallback) ? fallback : '#2563eb';
    }
    function planIdentityKey(plan) {
        if (!plan) return '';
        return plan.cloud_key || plan.cloud_origin || (plan.id != null ? String(plan.id) : '');
    }
    function copiedColorsStorageKey(plan) {
        const key = planIdentityKey(plan);
        return key ? `reloncavi.planCopiedColors.${key}` : '';
    }
    function readCopiedColors(plan) {
        const key = copiedColorsStorageKey(plan);
        if (!key) return [];
        try {
            const raw = localStorage.getItem(key);
            if (raw) {
                const parsed = JSON.parse(raw);
                if (Array.isArray(parsed)) {
                    const clean = parsed
                        .filter(item => item && /^#[0-9a-f]{6}$/i.test(String(item.color || '')))
                        .map(item => ({ color: String(item.color).toLowerCase(), label: String(item.label || '').slice(0, 80) }));
                    copiedColorsByPlan.set(key, clean);
                    return clean;
                }
            }
        } catch (_) {}
        return copiedColorsByPlan.get(key) || [];
    }
    function rememberCopiedColor(plan, color, label = '') {
        const key = copiedColorsStorageKey(plan);
        if (!key) return;
        const normalized = normalizeHexColor(color);
        const existing = readCopiedColors(plan);
        const next = [{ color: normalized, label: String(label || '').trim().slice(0, 80) },
            ...existing.filter(item => item.color !== normalized)].slice(0, MAX_COPIED_COLORS);
        copiedColorsByPlan.set(key, next);
        try { localStorage.setItem(key, JSON.stringify(next)); } catch (_) {}
    }
    function syncCopiedColorSelection() {
        const selected = normalizeHexColor(byId('newButtonColor').value);
        for (const swatch of byId('newButtonCopiedColors').querySelectorAll('.new-button-color-swatch')) {
            const match = swatch.dataset.copiedColor === selected;
            swatch.classList.toggle('is-selected', match);
            swatch.setAttribute('aria-pressed', String(match));
        }
        const dot = resumePill.querySelector('.new-button-resume-dot');
        if (dot) dot.style.backgroundColor = selected;
    }
    function renderCopiedColors(plan) {
        const wrap = byId('newButtonCopiedColorsWrap');
        const list = byId('newButtonCopiedColors');
        const colors = readCopiedColors(plan);
        list.replaceChildren();
        wrap.hidden = !colors.length;
        for (const entry of colors) {
            const swatch = document.createElement('button');
            swatch.type = 'button';
            swatch.className = 'new-button-color-swatch';
            swatch.dataset.copiedColor = entry.color;
            swatch.style.backgroundColor = entry.color;
            const desc = entry.label ? `${entry.label} (${entry.color})` : entry.color;
            swatch.title = `Usar color ${desc}`;
            swatch.setAttribute('aria-label', `Usar color ${desc}`);
            swatch.setAttribute('aria-pressed', 'false');
            swatch.addEventListener('click', () => {
                byId('newButtonColor').value = entry.color;
                syncCopiedColorSelection();
                message(newButtonModal, entry.label ? `Color seleccionado de «${entry.label}».` : `Color ${entry.color} seleccionado.`);
            });
            list.append(swatch);
        }
        syncCopiedColorSelection();
    }
    function matchesMinimized(context) {
        if (!minimizedDraft || !context) return false;
        if (minimizedDraft.userId !== context.user || minimizedDraft.kind !== context.kind) return false;
        const planKey = planIdentityKey(context.plan);
        return minimizedDraft.planKey ? minimizedDraft.planKey === planKey : minimizedDraft.planId === context.plan.id;
    }
    function syncResumePill() {
        const current = active();
        const inPlanView = (current?.kind === 'pdf' && Boolean(byId('viewImportPDF')?.classList.contains('active')))
            || (current?.kind === 'dxf' && Boolean(byId('viewImportAutoCAD')?.classList.contains('active')));
        const show = Boolean(
            minimizedDraft && !newButton && !colorPickState
            && current
            && matchesMinimized({ kind: current.kind, plan: current.plan, user: appState.user?.id })
            && inPlanView
            && !window.projectWorkspace?.absolute
        );
        resumePill.hidden = !show;
        if (show) {
            const dot = resumePill.querySelector('.new-button-resume-dot');
            if (dot) dot.style.backgroundColor = normalizeHexColor(byId('newButtonColor').value);
        }
    }
    function clearMinimizedDraft() {
        if (colorPickState) cancelColorPick({ reopen: false });
        minimizedDraft = null;
        draftAssignmentReady = false;
        syncResumePill();
    }
    function stopColorPickUi() {
        colorPickBanner.hidden = true;
        active()?.viewport?.classList.remove('picking-button-color');
        document.querySelectorAll('.pdf-plan-viewport.picking-button-color, .dxf-viewport.picking-button-color').forEach(node => node.classList.remove('picking-button-color'));
    }
    function cancelColorPick({ reopen = true } = {}) {
        if (!colorPickState) return;
        const { draft } = colorPickState;
        colorPickState = null;
        stopColorPickUi();
        if (reopen && valid(draft.context)) {
            draft.suspendReason = null;
            newButtonModal.controller.show();
            syncResumePill();
        } else {
            if (newButton === draft) {
                newButton = null;
                draft.resolve(null);
            }
            syncResumePill();
        }
    }
    async function startColorPick() {
        if (!newButton || newButton.copySource || !valid(newButton.context)) return;
        const draft = newButton;
        const items = (draft.context.kind === 'pdf' ? draft.context.plan.markers : draft.context.plan.motors) || [];
        if (!items.length) {
            message(newButtonModal, 'Este plano todavía no tiene botones para copiar su color.', true);
            return;
        }
        colorPickState = { draft };
        draft.suspendReason = 'pick-color';
        await hide(newButtonModal);
        if (colorPickState?.draft !== draft || !valid(draft.context)) {
            stopColorPickUi();
            return;
        }
        const viewport = active()?.viewport;
        viewport?.classList.add('picking-button-color');
        colorPickBanner.hidden = false;
        syncResumePill();
        if (!window.projectWorkspace?.full) {
            viewport?.scrollIntoView({ behavior: 'smooth', block: 'center' });
        } else {
            window.projectWorkspace.reportStatus('Toca un botón del plano para copiar su color.');
        }
    }
    function handlePickedMarker(marker) {
        if (!colorPickState) return false;
        const { draft } = colorPickState;
        colorPickState = null;
        stopColorPickUi();
        if (!valid(draft.context)) {
            if (newButton === draft) {
                newButton = null;
                draft.resolve(null);
            }
            syncResumePill();
            return true;
        }
        const color = normalizeHexColor(marker?.button_color || defaultPlanButtonColor);
        const label = (marker?.label || marker?.name || '').trim();
        rememberCopiedColor(draft.context.plan, color, label);
        byId('newButtonColor').value = color;
        renderCopiedColors(draft.context.plan);
        draft.suspendReason = null;
        message(newButtonModal, label ? `Color copiado de «${label}».` : 'Color copiado del plano.');
        newButtonModal.controller.show();
        syncResumePill();
        return true;
    }

    function message(dialog, text, error = false) {
        const node = dialog.element.querySelector('.excel-manager-status');
        node.textContent = text;
        node.classList.toggle('text-danger', error);
    }
    function busy(dialog, value) {
        const lockedSector = dialog === newButtonModal && Boolean(newButton?.context?.plan.permissions?.allowed_sector_id);
        dialog.element.querySelectorAll('button,select,input,textarea').forEach(node => {
            if (node.closest('[data-maintenance-assignment]')) return;
            if (!value && node.id === 'newButtonSector' && lockedSector) { node.disabled = true; return; }
            node.disabled = value;
        });
        const assignment = dialog.element.querySelector('[data-maintenance-assignment]');
        if (assignment) assignment.disabled = value;
    }
    async function hide(dialog) {
        await dialog.ready;
        if (!dialog.element.classList.contains('show')) return;
        const hidden = new Promise(resolve => dialog.element.addEventListener('hidden.bs.modal', resolve, { once: true }));
        dialog.controller.hide();
        await hidden;
    }
    async function request(url, data, file) {
        const options = { credentials: 'same-origin', cache: 'no-store' };
        if (file) {
            const body = new FormData();
            body.append('file', data ? file : await window.workbookFields.normalizeUpload(file));
            if (data?.origin === 'upload') body.append('placement', JSON.stringify(data));
            else for (const [key, value] of Object.entries(data || {})) body.append(key, value);
            Object.assign(options, { method: 'POST', headers: { 'X-CSRFToken': csrfToken() }, body });
        } else if (data !== undefined) {
            Object.assign(options, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() }, body: JSON.stringify(data) });
        }
        const response = await fetch(url, options);
        const result = await response.json().catch(() => ({}));
        if (!response.ok) {
            if (response.status === 401) window.appAuth?.expire();
            const error = new Error(result.error || 'No se pudo actualizar el Excel del plano.');
            error.status = response.status;
            throw error;
        }
        return result;
    }
    function target() {
        const current = active();
        return current ? { kind: current.kind, plan: current.plan, user: appState.user.id, epoch } : null;
    }
    function valid(context) {
        return context && context.epoch === epoch && context.user === appState.user?.id && active()?.kind === context.kind && active()?.plan.id === context.plan.id;
    }
    function apply(context, data) {
        if (!valid(context)) return false;
        const keys = ['workbook', 'workbook_mode', 'sheet_options', 'button_categories', 'listings', 'listing', 'binding_counts'];
        for (const key of keys) if (key in data) context.plan[key] = data[key];
        Object.assign(active().plan, Object.fromEntries(keys.filter(key => key in data).map(key => [key, data[key]])));
        window.projectWorkspace.update();
        return true;
    }
    async function load(context) {
        const data = await request(context.plan.workbook_url);
        apply(context, data);
        return data;
    }

    function updateNewButtonMaintenance() {
        const category = byId('newButtonCategory');
        const piece = byId('newButtonPiece').selectedOptions[0];
        const pieceCategory = byId('newButtonOrigin').value === 'piece' ? piece?.dataset.categoryId : null;
        const assigned = pieceCategory ? [...category.options].find(option => option.value === pieceCategory) : category.selectedOptions[0];
        newButtonMaintenance.setRequired(Boolean(newButton?.copySource?.maintenance_required) || assigned?.dataset.maintenanceRequired === 'true');
    }

    function fillSectors(select, context, selected, choose = false) {
        const allSectors = context.plan.sectors || [];
        const allowedSectorId = select.id === 'newButtonSector' ? context.plan.permissions?.allowed_sector_id : null;
        const sectors = allowedSectorId ? allSectors.filter(sector => sector.id === allowedSectorId) : allSectors;
        if (allowedSectorId) {
            select.replaceChildren(...sectors.map(sector =>
                new Option(context.kind === 'pdf' ? `${sector.name} · Página ${sector.page}` : sector.name, sector.id)));
            if (sectors.length) select.value = sectors[0].id;
            select.disabled = true;
            return;
        }
        select.disabled = false;
        select.replaceChildren(new Option('Sin sector', 'none'), ...sectors.map(sector =>
            new Option(context.kind === 'pdf' ? `${sector.name} · Página ${sector.page}` : sector.name, sector.id)));
        if (choose) select.prepend(new Option('Elige un sector o Sin sector', ''));
        select.value = sectors.some(sector => sector.id === selected) ? selected : (choose ? '' : 'none');
    }

    async function newButtonOptions(copySource = null, restore = null) {
        if (colorPickState) {
            cancelColorPick({ reopen: true });
            return null;
        }
        if (newButton || !(await window.workbookEditor.requestClose())) return null;
        const context = target();
        if (!context) return null;
        const sectors = context.plan.sectors || [];
        const restoring = !copySource && !restore && matchesMinimized(context);
        const selection = new Promise(resolve => { newButton = { context, resolve, result: null, copySource, recoveredFile: restore?.file || null, suspendReason: null }; });
        byId('newPlanButtonTitle').textContent = copySource ? (sectors.length ? 'Opciones de la copia' : 'Mantención de la copia') : 'Añadir botón';
        byId('newButtonOptions').hidden = Boolean(copySource);
        byId('btnMinimizeNewButton').hidden = Boolean(copySource);
        byId('newButtonSectorOptions').hidden = !sectors.length;
        const prevSector = restoring ? byId('newButtonSector').value : copySource?.sector_id;
        fillSectors(byId('newButtonSector'), context, prevSector, !copySource);
        if (!restoring) {
            if (!copySource) minimizedDraft = null;
            draftAssignmentReady = false;
            byId('newButtonName').value = '';
            byId('newButtonName').maxLength = context.kind === 'dxf' ? 255 : 120;
            byId('newButtonColor').value = normalizeHexColor(defaultPlanButtonColor);
            newButtonMaintenance.set(null);
            newButtonAssignment.set(null);
            byId('newButtonDescriptionEnabled').checked = false;
            byId('newButtonDescriptionOptions').hidden = true;
            byId('newButtonDescriptions').replaceChildren();
            byId('newButtonFile').value = '';
            byId('newButtonOrigin').value = 'blank';
            for (const id of ['UploadOptions', 'SheetOptions', 'PieceOptions']) byId('newButton' + id).hidden = true;
            byId('newButtonCategory').replaceChildren(new Option('Elija una categoría', ''));
        }
        if (!copySource) renderCopiedColors(context.plan);
        updateNewButtonMaintenance();
        message(newButtonModal, restoring ? 'Continuando con los datos guardados.' : '');
        const hasCachedPlan = !copySource && Array.isArray(context.plan.button_categories) && context.plan.button_categories.length > 0 && Array.isArray(context.plan.sheet_options);
        const userId = appState.user?.id || null;
        const canAdmin = Boolean(appState.user?.permissions?.can_administer);
        const hasCachedAssign = !canAdmin || (maintenanceAssignmentCache.userId === userId && (Date.now() - maintenanceAssignmentCache.at) < 60_000);
        let appliedAssign = restoring && draftAssignmentReady;
        const applyRestore = () => {
            if (restore?.form) {
                const form = restore.form;
                if (form.sector && [...byId('newButtonSector').options].some(o => o.value === form.sector)) byId('newButtonSector').value = form.sector;
                if (form.category && [...byId('newButtonCategory').options].some(o => o.value === form.category)) byId('newButtonCategory').value = form.category;
                if (form.name) byId('newButtonName').value = form.name;
                if (form.color) {
                    byId('newButtonColor').value = form.color;
                    syncCopiedColorSelection();
                }
                byId('newButtonDescriptionEnabled').checked = Boolean(form.descriptionEnabled);
                byId('newButtonDescriptionOptions').hidden = !form.descriptionEnabled;
                byId('newButtonDescriptions').replaceChildren();
                for (const row of form.descriptions || []) {
                    byId('btnNewButtonAddDescription').click();
                    const added = byId('newButtonDescriptions').lastElementChild;
                    if (added) {
                        added.querySelector('input').value = row.key || '';
                        added.querySelector('textarea').value = row.value || '';
                    }
                }
                byId('newButtonOrigin').value = form.origin || 'upload';
                for (const [id, value] of [['UploadOptions','upload'], ['SheetOptions','sheet'], ['PieceOptions','piece']]) {
                    byId('newButton' + id).hidden = byId('newButtonOrigin').value !== value;
                }
                if (form.sheet && [...byId('newButtonSheet').options].some(o => o.value === form.sheet)) {
                    byId('newButtonSheet').value = form.sheet;
                }
                if (form.maintenance) newButtonMaintenance.set(form.maintenance);
                updateNewButtonMaintenance();
            }
            if (restore?.file) {
                try {
                    const transfer = new DataTransfer();
                    transfer.items.add(restore.file);
                    byId('newButtonFile').files = transfer.files;
                } catch (_) {}
                message(newButtonModal, `Archivo listo: ${restore.file.name}`);
                startPreStage(newButton, restore.file);
            } else if (restore?.cancelled) {
                message(newButtonModal, 'No se seleccionó ningún archivo. Puedes elegir otro o continuar.');
            }
        };
        const populateOptions = (data, assignmentData) => {
            if (assignmentData !== undefined && !appliedAssign) {
                const restoredAssign = restore?.form?.maintenance_assignment;
                const effectiveAssign = assignmentData && restoredAssign
                    ? {
                        ...assignmentData,
                        responsibles: Array.isArray(restoredAssign.responsibles) ? restoredAssign.responsibles : assignmentData.responsibles,
                        supervisors: Array.isArray(restoredAssign.supervisors) ? restoredAssign.supervisors : assignmentData.supervisors,
                    }
                    : assignmentData;
                newButtonAssignment.set(effectiveAssign);
                appliedAssign = true;
                draftAssignmentReady = true;
            }
            if (!data) return;
            const prevCategory = byId('newButtonCategory').value;
            const prevSheet = byId('newButtonSheet').value;
            byId('newButtonCategory').replaceChildren(new Option('Elija una categoría', ''), ...data.button_categories.map(item => maintenanceFields.categoryOption(item)));
            byId('newButtonSheet').replaceChildren(new Option('Elija una hoja', ''), ...data.sheet_options.filter(row => !row.is_listing).map(row => new Option(row.name, row.name)));
            if (prevCategory && [...byId('newButtonCategory').options].some(o => o.value === prevCategory)) byId('newButtonCategory').value = prevCategory;
            if (prevSheet && [...byId('newButtonSheet').options].some(o => o.value === prevSheet)) byId('newButtonSheet').value = prevSheet;
            updateNewButtonMaintenance();
            if (!data.button_categories.length) message(newButtonModal, 'Cree una categoría para añadir botones.', true);
            else if (byId('newPlanButtonTitle').closest('.modal')?.querySelector('.excel-manager-status')?.textContent === 'Cree una categoría para añadir botones.') message(newButtonModal, '');
        };
        if (hasCachedPlan) {
            populateOptions({ button_categories: context.plan.button_categories, sheet_options: context.plan.sheet_options },
                hasCachedAssign ? (canAdmin ? maintenanceAssignmentCache.data : null) : undefined);
            applyRestore();
        } else if (hasCachedAssign) {
            populateOptions(null, canAdmin ? maintenanceAssignmentCache.data : null);
        }
        resumePill.hidden = true;
        newButtonModal.controller.show();
        if (!hasCachedPlan && !copySource && !restoring) busy(newButtonModal, true);
        const loadPlanTask = copySource ? Promise.resolve(null) : load(context).catch(error => {
            if (hasCachedPlan || window.relOffline?.projectUnavailable?.(error)) {
                return { button_categories: context.plan.button_categories || [], sheet_options: context.plan.sheet_options || [] };
            }
            throw error;
        });
        const assignTask = !canAdmin ? Promise.resolve(null)
            : hasCachedAssign ? Promise.resolve(maintenanceAssignmentCache.data)
            : request('/api/buttons/maintenance-assignment/').then(res => {
                maintenanceAssignmentCache = { userId, data: res, at: Date.now() };
                return res;
            }).catch(() => null);
        try {
            const [data, assignmentData] = await Promise.all([loadPlanTask, assignTask]);
            if (newButton?.context === context) {
                populateOptions(data, assignmentData);
                if (!hasCachedPlan) applyRestore();
            }
        } catch (error) {
            if (newButton?.context === context) message(newButtonModal, error.message, true);
        } finally {
            if (newButton?.context === context) busy(newButtonModal, false);
            restore?.onReady?.();
        }
        return selection;
    }

    async function chooseNewButtonSource() {
        const draft = newButton;
        if (!draft || !valid(draft.context)) return;
        const selection = byId('newButtonSectorOptions').hidden ? undefined : byId('newButtonSector').value;
        if (selection === '') return message(newButtonModal, 'Elige un sector o selecciona Sin sector.', true);
        const sector_id = selection === 'none' ? '' : selection;
        let maintenance, assignment;
        try {
            maintenance = newButtonMaintenance.read();
            assignment = newButtonAssignment.read();
        }
        catch (error) { message(newButtonModal, error.message, true); return; }
        if (draft.copySource) {
            draft.result = { origin: 'copy', copy_button_id: draft.copySource.id, sector_id, maintenance,
                maintenance_assignment: assignment };
            await hide(newButtonModal);
            return;
        }
        const origin = byId('newButtonOrigin').value;
        const file = origin === 'upload' ? (byId('newButtonFile').files[0] || draft.recoveredFile) : undefined;
        if (!byId('newButtonCategory').value) return message(newButtonModal, 'Seleccione una categoría.', true);
        if (origin === 'upload' && !file) return message(newButtonModal, 'Seleccione un archivo Excel, OpenDocument o CSV.', true);
        if (origin === 'piece' && !byId('newButtonPiece').value) return message(newButtonModal, 'Seleccione una pieza.', true);
        if (origin === 'sheet' && !byId('newButtonSheet').value) return message(newButtonModal, 'Seleccione una hoja.', true);
        const descriptions = [...byId('newButtonDescriptions').children].map(row => ({key: row.querySelector('input').value.trim(), value: row.querySelector('textarea').value}));
        if (descriptions.some(row => !row.key) || new Set(descriptions.map(row => row.key.toLocaleLowerCase())).size !== descriptions.length) return message(newButtonModal, 'Cada descripción necesita una clave distinta.', true);
        busy(newButtonModal, true);
        if (file) message(newButtonModal, 'Preparando el archivo…');
        try {
            let upload, stagedFileId;
            if (file) {
                const key = `${file.name}:${file.size}:${file.lastModified}`;
                if (navigator.onLine && !window.relOffline?.offline) {
                    try {
                        const staged = await (draft.staged && draft.stagedKey === key ? draft.staged : startPreStage(draft, file));
                        stagedFileId = staged?.staged_file_id;
                    } catch (error) {
                        if (error.status === 400 || error.status === 401) throw error;
                    }
                }
                if (!stagedFileId) upload = await normalizeButtonUpload(file);
            }
            if (newButton !== draft || !valid(draft.context)) return;
            draft.result = { origin, saved_piece_id:origin === 'piece' ? Number(byId('newButtonPiece').value) : undefined,
                sheet: origin === 'sheet' ? byId('newButtonSheet').value : undefined,
                category_id: byId('newButtonCategory').value, show_description: byId('newButtonDescriptionEnabled').checked,
                button_color: byId('newButtonColor').value, descriptions: descriptions.length ? descriptions : undefined, maintenance,
                maintenance_assignment: assignment, sector_id,
                name: byId('newButtonName').value.trim() || undefined, label: byId('newButtonName').value.trim() || undefined,
                staged_file_id: stagedFileId, file: upload };
            await hide(newButtonModal);
        } catch (error) {
            if (newButton === draft) message(newButtonModal, error.message, true);
        } finally {
            if (newButton === draft) busy(newButtonModal, false);
        }
    }

    function sourceSelected(id, sheet, result) {
        const current = active();
        const items = current?.kind === 'pdf' ? current.plan.markers : current?.plan.motors;
        for (const item of items || []) {
            const workbook = current.kind === 'pdf' ? item.workbook : item.excel;
            if (workbook?.id !== id) continue;
            workbook.preferred_sheet = item.source_sheet = sheet;
            const updated=result?.marker || result?.motor;
            if (updated?.id === item.id) Object.assign(item,updated);
        }
        window.projectWorkspace?.dirty();
    }
    async function reopen(context, plan, markerId) {
        if (!valid(context)) return null;
        const options = { versionChecked: true, resumeDraft: Boolean(plan.is_draft) };
        if (context.kind === 'pdf') await window.pdfWorkflow.open(plan, options);
        else await window.planWorkflow.open(plan, options);
        context.plan = active().plan;
        if (markerId) {
            if (context.kind === 'pdf') await window.pdfWorkflow.select(markerId);
            else window.planWorkflow.select(markerId);
        }
        return (context.kind === 'pdf' ? context.plan.markers : context.plan.motors).find(item => item.id === markerId);
    }

    async function manage() {
        if (!(await window.workbookEditor.requestClose())) return;
        bookTarget = target();
        if (!bookTarget) return;
        message(bookModal, ''); bookModal.controller.show(); busy(bookModal, true);
        for (const id of ['btnPlanExcelTemplate', 'btnPlanExcelImport']) byId(id).hidden = !bookTarget.plan.permissions?.can_change_excel;
        try {
            const data = await load(bookTarget);
            byId('planWorkbookName').textContent = data.workbook.name;
            byId('downloadPlanWorkbook').href = data.workbook.download_url;
            byId('downloadPlanWorkbook').download = data.workbook.name;
        } catch (error) { message(bookModal, error.message, true); }
        finally { busy(bookModal, false); }
    }
    async function replaceWorkbook(data, file) {
        const context = bookTarget;
        if (!valid(context) || !context.plan.permissions?.can_change_excel) return;
        busy(bookModal, true); message(bookModal, 'Preparando Excel…');
        try {
            const result = await request(context.plan.workbook_url, data, file);
            if (!valid(context)) return;
            await hide(bookModal);
            await reopen(context, result.plan);
            window.projectWorkspace.dirty();
        } catch (error) { message(bookModal, error.message, true); }
        finally { busy(bookModal, false); }
    }

    async function assign(kind, plan, marker) {
        if (!plan.permissions?.can_change_plan || !marker.can_edit) return;
        if (!(await window.workbookEditor.requestClose())) return;
        assignment = { ...target(), kind, plan, marker };
        if (!valid(assignment)) return;
        byId('buttonWorkbookImport').hidden = true;
        byId('sheetCategoryMaintenanceFields').hidden = true;
        sheetCategoryMaintenance.set(null);
        message(sheetModal, ''); sheetModal.controller.show(); busy(sheetModal, true);
        const items = (kind === 'pdf' ? plan.markers : plan.motors) || [];
        byId('sheetAssignmentName').textContent = (marker.label || marker.name || '').trim() || `Botón ${items.findIndex(item => item.id === marker.id) + 1}`;
        byId('sheetButtonDescriptionEnabled').checked = marker.show_description === true;
        byId('buttonSectorOptions').hidden = !plan.sectors?.length;
        if (plan.sectors?.length) fillSectors(byId('buttonSector'), assignment, window.planSectors.sectorForButton(marker));

        try {
            const data = await load(assignment);
            const select = byId('planMotorSheet');
            select.replaceChildren(new Option('Elija una hoja de motor', ''));
            for (const sheet of data.sheet_options.filter(sheet => !sheet.is_listing)) {
                const count = data.binding_counts?.[sheet.name] || 0;
                select.append(new Option(sheet.name + (count > 1 ? ` · ${count} botones` : ''), sheet.name));
            }
            select.value = marker.sheet_name || '';
            const category = byId('sheetButtonCategory');
            category.replaceChildren(new Option('Sin categoría', ''));
            for (const item of data.button_categories) category.append(maintenanceFields.categoryOption(item));
            category.value = marker.category_id || '';
            updateSheetCategoryMaintenance();
            byId('sharedMotorSheetHint').textContent = 'Los botones que usan la misma hoja comparten sus datos.';
        } catch (error) { message(sheetModal, error.message, true); }
        finally { busy(sheetModal, false); }
    }
    async function linkSheet(values, file) {
        const context = assignment;
        if (!valid(context)) return;
        busy(sheetModal, true); message(sheetModal, 'Vinculando hoja…');
        try {
            const tracker = window.projectWorkspace?.trackAutoSaveUpload;
            await (tracker
                ? tracker(context.plan, {
                    label: file ? 'Subiendo Excel del botón a la nube…' : 'Actualizando ficha del botón en la nube…',
                    doneLabel: file ? 'Excel del botón subido a la nube' : 'Ficha del botón subida a la nube',
                    anchor: () => {
                        const markerId = context.marker?.id;
                        const pin = context.kind === 'pdf'
                            ? (markerId && document.querySelector(`#pdfViewport .pdf-plan-marker[data-pdf-marker-id="${markerId}"]`))
                            : (markerId && (document.querySelector(`#dxfViewport [data-motor-id="${markerId}"] .motor-pin`)
                                || document.querySelector(`#dxfViewport [data-motor-id="${markerId}"]`)));
                        return pin || document.getElementById(context.kind === 'pdf' ? 'btnPdfAssignDevice' : 'btnAssignExcel')
                            || document.getElementById(context.kind === 'pdf' ? 'btnPdfExportProject' : 'btnCadAssignListing');
                    },
                }, () => request(context.marker.assign_url, values, file))
                : request(context.marker.assign_url, values, file));
            const plan = await request(context.plan.detail_url);
            if (!valid(context)) return;
            await hide(sheetModal);
            const marker = await reopen(context, plan, context.marker.id);
            window.projectWorkspace.dirty();
            const book = context.kind === 'pdf' ? marker?.workbook : marker?.excel;
            if (book && values.action !== 'set_category') await window.workbookEditor.open({ ...book, removeMarker: window.projectWorkspace.selected?.remove });
        } catch (error) { message(sheetModal, error.message, true); }
        finally { busy(sheetModal, false); }
    }

    async function previewButtonFile(file, sourceSheet = '') {
        const context = assignment;
        if (!valid(context)) return;
        busy(sheetModal, true);
        message(sheetModal, 'Leyendo hojas del archivo…');
        byId('buttonWorkbookImport').hidden = true;
        try {
            const upload = sourceSheet ? file : await normalizeButtonUpload(file);
            if (context !== assignment || !valid(context)) return;
            const data = await request(context.marker.assign_url, { action: 'inspect', source_sheet: sourceSheet }, upload);
            if (context !== assignment || !valid(context)) return;
            context.upload = upload;
            const select = byId('buttonWorkbookSheet');
            select.replaceChildren(...data.sheets.map(name => new Option(name, name)));
            select.value = data.source_sheet;
            if (!sourceSheet) byId('buttonWorkbookFilename').textContent = file.name;
            const preview = byId('buttonWorkbookPreview');
            preview.replaceChildren(...data.rows.map(row => {
                const line = document.createElement('tr');
                for (const value of row) line.insertCell().textContent = value;
                return line;
            }));
            byId('buttonWorkbookImport').hidden = false;
            message(sheetModal, 'Solo se incorporará la hoja que seleccione.');
        } catch (error) {
            if (context === assignment) message(sheetModal, error.message, true);
        } finally {
            if (context === assignment) busy(sheetModal, false);
        }
    }

    function renderListings(context, data) {
        const container = byId('planListingsRows');
        container.replaceChildren();
        if (!data.listings.length) container.textContent = 'Agregue un listado para comenzar.';
        for (const listing of data.listings) {
            const row = document.createElement('div'); row.className = 'excel-listing-row';
            const open = document.createElement('button'); open.type = 'button'; open.className = 'btn btn-light text-start flex-grow-1';
            open.textContent = listing.name + (listing.is_primary ? ' · Original' : listing.is_protected ? ' · Protegido' : '');
            open.onclick = async () => { await hide(listingsModal); await openListings(listing.name); };
            row.append(open);
            if (context.plan.permissions?.can_change_excel) {
                const rename = document.createElement('button'); rename.type = 'button'; rename.className = 'btn btn-outline-secondary';
                rename.textContent = 'Cambiar nombre'; rename.setAttribute('aria-label', `Cambiar nombre de ${listing.name}`);
                rename.onclick = () => {
                    if (context !== listingTarget || !valid(context)) return;
                    byId('planListingRename').dataset.listingId = listing.id;
                    byId('planListingRename').hidden = false;
                    byId('planListingName').value = listing.name;
                    message(listingsModal, '');
                    byId('planListingName').focus(); byId('planListingName').select();
                };
                row.append(rename);
            }
            if (listing.can_delete) {
                const remove = document.createElement('button'); remove.type = 'button'; remove.className = 'btn btn-outline-danger';
                remove.setAttribute('aria-label', `Eliminar ${listing.name}`); remove.title = 'Eliminar listado'; remove.dataset.listingId = listing.id;
                remove.innerHTML = '<i class="bi bi-trash" aria-hidden="true"></i>';
                remove.onclick = async () => {
                    if (await window.confirmAppAction('Eliminar listado', `¿Eliminar el listado «${listing.name}»?`, 'Eliminar listado', { danger: true })) {
                        if (context === listingTarget) await changeListing({ action: 'delete', listing_id: listing.id });
                    }
                };
                row.append(remove);
            }
            container.append(row);
        }
        const primary = data.listings.find(row => row.is_primary);
        const select = byId('planPrimaryListingSheet');
        select.replaceChildren(new Option('Elija una hoja', ''));
        for (const sheet of data.sheet_options) {
            if (sheet.name === primary?.name || (!sheet.is_listing && !data.binding_counts?.[sheet.name])) select.append(new Option(sheet.name, sheet.name));
        }
        select.value = primary?.name || '';
        const additional = byId('planAdditionalListingSheet');
        additional.replaceChildren(new Option('Elija una hoja libre', ''));
        for (const sheet of data.sheet_options.filter(sheet => !sheet.is_listing && !data.binding_counts?.[sheet.name])) additional.append(new Option(sheet.name, sheet.name));
    }
    async function listings() {
        if (!(await window.workbookEditor.requestClose())) return;
        listingTarget = target(); if (!listingTarget) return;
        const context = listingTarget;
        if (!context.plan.permissions?.can_change_excel) return;
        byId('planListingRename').hidden = true;
        delete byId('planListingRename').dataset.listingId;
        byId('planListingImport').hidden = true;
        byId('planListingOptions').hidden = Boolean(context.plan.listings?.length);
        byId('btnAddPlanListing').hidden = !byId('planListingOptions').hidden;
        message(listingsModal, ''); listingsModal.controller.show(); busy(listingsModal, true);
        try { renderListings(context, await load(context)); }
        catch (error) { message(listingsModal, error.message, true); }
        finally { busy(listingsModal, false); }
    }
    async function previewListing(file) {
        const context = listingTarget;
        if (!valid(context)) return;
        busy(listingsModal, true);
        byId('planListingImport').hidden = true;
        try {
            const upload = await window.workbookFields.normalizeUpload(file);
            if (context !== listingTarget || !valid(context)) return;
            const result = await request(context.plan.assign_listing_url, { action: 'inspect' }, upload);
            if (context !== listingTarget || !valid(context)) return;
            context.upload = upload;
            byId('planListingSourceSheet').replaceChildren(...result.sheets.map(name => new Option(name, name)));
            byId('planListingImport').hidden = false;
            message(listingsModal, '');
        } catch (error) { message(listingsModal, error.message, true); }
        finally { busy(listingsModal, false); }
    }
    async function changeListing(values, file) {
        const context = listingTarget; if (!valid(context)) return;
        busy(listingsModal, true); message(listingsModal, 'Actualizando listados…');
        try {
            const data = await request(context.plan.assign_listing_url, values, file);
            if (!apply(context, data)) return;
            window.projectWorkspace.dirty(); renderListings(context, data);
            if (values?.action === 'rename') {
                byId('planListingRename').hidden = true;
                delete byId('planListingRename').dataset.listingId;
            }
            message(listingsModal, values?.action === 'rename'
                ? (context.plan.auto_save ? 'Nombre actualizado.' : 'Nombre actualizado. Pulsa «Guardar plano» para conservarlo.')
                : 'Listados actualizados.');
            if (values?.action === 'add' || file) {
                await hide(listingsModal);
                await openListings(data.listings.at(-1)?.name);
            }
        } catch (error) { message(listingsModal, error.message, true); }
        finally { busy(listingsModal, false); }
    }
    async function openWorkbook() {
        const context = target();
        if (!context) return;
        try {
            const data = await load(context);
            if (valid(context)) await window.workbookEditor.open({ ...data.workbook, context: 'plan' });
        } catch (error) { window.projectWorkspace.reportError(error.message); }
    }
    async function openListings(name) {
        const context = target(); if (!context) return;
        try {
            const data = await load(context);
            if (!data.listing) { await listings(); return; }
            await window.workbookEditor.open({ ...data.listing, context: 'listing', preferred_sheet: name || data.listing.preferred_sheet });
        } catch (error) { window.projectWorkspace.reportError(error.message); }
    }

    byId('btnPlanExcelTemplate').onclick = () => replaceWorkbook({ action: 'template' });
    byId('btnPlanExcelImport').onclick = () => {
        savePickerContext('plan-workbook');
        byId('planWorkbookInput').click();
    };
    byId('planWorkbookInput').onchange = event => { clearPickerContext(); const file = event.target.files[0]; event.target.value = ''; if (file) replaceWorkbook(undefined, file); };
    byId('planWorkbookInput').addEventListener('cancel', clearPickerContext);
    byId('btnAssignWorkbookSheet').onclick = () => { const sheet = byId('planMotorSheet').value; if (sheet) linkSheet({ sheet }); else message(sheetModal, 'Elija una hoja.', true); };
    byId('btnAssignBlankSheet').onclick = () => linkSheet({ blank: true });
    byId('btnAssignSavedMotorSheet').onclick = async () => { await hide(sheetModal); window.pieceLibrary.chooseForTarget(); };
    function updateSheetCategoryMaintenance() {
        const selected = byId('sheetButtonCategory').selectedOptions[0];
        const missing = selected?.dataset.maintenanceRequired === 'true' && !assignment?.marker.maintenance;
        byId('sheetCategoryMaintenanceFields').hidden = !missing;
        sheetCategoryMaintenance.setRequired(missing);
    }
    byId('sheetButtonCategory').onchange = updateSheetCategoryMaintenance;
    byId('btnSaveButtonCategory').onclick = () => {
        const values = { action: 'set_category', category_id: byId('sheetButtonCategory').value };
        if (!byId('sheetCategoryMaintenanceFields').hidden) {
            try { values.maintenance = sheetCategoryMaintenance.read(); }
            catch (error) { message(sheetModal, error.message, true); return; }
        }
        linkSheet(values);
    };
    byId('newButtonCategory').onchange = updateNewButtonMaintenance;
    byId('newButtonPiece').onchange = event => {
        const id = event.target.selectedOptions[0]?.dataset.categoryId;
        const category = byId('newButtonCategory');
        if (id && [...category.options].some(option => option.value === id)) category.value = id;
        updateNewButtonMaintenance();
    };
    byId('newButtonColor').addEventListener('input', syncCopiedColorSelection);
    byId('newButtonColor').addEventListener('change', syncCopiedColorSelection);
    byId('btnPickButtonColor').addEventListener('click', startColorPick);
    byId('btnCancelColorPick').addEventListener('click', () => cancelColorPick({ reopen: true }));
    minimizeBtn.addEventListener('click', () => {
        if (!newButton || newButton.copySource || !valid(newButton.context)) return;
        minimizedDraft = {
            kind: newButton.context.kind,
            planKey: planIdentityKey(newButton.context.plan),
            planId: newButton.context.plan.id,
            userId: newButton.context.user,
        };
        newButton.suspendReason = 'minimize';
        newButtonModal.controller.hide();
    });
    byId('btnResumeNewButton').addEventListener('click', () => {
        if (active()) active().setMode('add');
    });
    byId('btnDiscardMinimizedButton').addEventListener('click', () => {
        clearMinimizedDraft();
    });
    document.addEventListener('keydown', event => {
        if (event.key === 'Escape' && colorPickState) {
            event.preventDefault();
            event.stopImmediatePropagation();
            cancelColorPick({ reopen: true });
        }
    }, true);
    newButtonModal.element.addEventListener('shown.bs.modal', () => {
        resumePill.hidden = true;
        syncCopiedColorSelection();
    });
    newButtonModal.element.addEventListener('hidden.bs.modal', () => {
        if (newButton?.suspendReason === 'pick-color') return;
        const draft = newButton;
        newButton = null;
        if (draft?.suspendReason !== 'minimize') {
            minimizedDraft = null;
            draftAssignmentReady = false;
        }
        syncResumePill();
        draft?.resolve(valid(draft.context) ? draft.result : null);
    });
    byId('newButtonDescriptionEnabled').onchange = event => {
        byId('newButtonDescriptionOptions').hidden = !event.target.checked;
    };
    byId('btnNewButtonAddDescription').onclick = () => {
        const rows = byId('newButtonDescriptions');
        if (rows.children.length >= 64) return;
        const row = document.createElement('div'); row.className = 'button-details-edit-row mb-2';
        row.innerHTML = '<input class="form-control form-control-sm" maxlength="100" placeholder="Clave" aria-label="Clave de descripción"><textarea class="form-control form-control-sm" maxlength="2000" rows="1" placeholder="Valor" aria-label="Valor de descripción"></textarea><button type="button" class="btn btn-outline-danger btn-sm" aria-label="Quitar descripción">Quitar</button>';
        row.querySelector('button').onclick = () => row.remove(); rows.append(row); row.querySelector('input').focus();
    };
    byId('newButtonOrigin').onchange = async () => {
        const origin = byId('newButtonOrigin').value;
        updateNewButtonMaintenance();
        for (const [id, value] of [['UploadOptions','upload'], ['SheetOptions','sheet'], ['PieceOptions','piece']]) byId('newButton' + id).hidden = origin !== value;
        if (origin !== 'piece') return;
        const draft=newButton;if(!draft) return;
        busy(newButtonModal,true);
        try {
            const data=await request('/api/piece-library/');
            if(newButton !== draft) return;
            const select = byId('newButtonPiece');
            select.replaceChildren(new Option('Elija una pieza',''));
            const addPieces = pieces => {
                for (const piece of pieces) {
                    const option = new Option(`${piece.category_name} - ${piece.name}`, piece.id);
                    option.dataset.categoryId = piece.category_id || '';
                    select.append(option);
                }
            };
            addPieces(data.pieces);
            updateNewButtonMaintenance();
            // Fetch remaining pages so all saved pieces are available.
            let offset=data.next_offset;
            while(offset !== null && offset !== undefined) {
                const more=await request(`/api/piece-library/?offset=${offset}`);
                if(newButton !== draft) return;
                addPieces(more.pieces);
                offset=more.next_offset;
            }
            message(newButtonModal,data.total ? '' : 'Todavía no hay piezas guardadas.');
        } catch(error) {if(newButton===draft) message(newButtonModal,error.message,true);}
        finally {if(newButton===draft) busy(newButtonModal,false);}
    };
    byId('newButtonFile').addEventListener('pointerdown', () => savePickerContext('new-button', { form: readNewButtonForm() }));
    byId('newButtonFile').addEventListener('click', () => savePickerContext('new-button', { form: readNewButtonForm() }));
    byId('newButtonFile').addEventListener('change', () => {
        clearPickerContext();
        const picked = byId('newButtonFile').files[0];
        if (newButton && picked) {
            newButton.recoveredFile = null;
            startPreStage(newButton, picked);
        }
    });
    byId('newButtonFile').addEventListener('cancel', clearPickerContext);
    byId('btnConfirmNewButton').onclick = chooseNewButtonSource;
    byId('btnAssignmentImportWorkbook').onclick = () => {
        savePickerContext('button-assign', { markerId: assignment?.marker?.id ?? null });
        byId('buttonWorkbookInput').click();
    };
    byId('buttonWorkbookInput').onchange = event => {
        clearPickerContext();
        const file = event.target.files[0];
        event.target.value = '';
        if (file) previewButtonFile(file);
    };
    byId('buttonWorkbookInput').addEventListener('cancel', clearPickerContext);
    byId('buttonWorkbookSheet').onchange = event => {
        if (assignment?.upload) previewButtonFile(assignment.upload, event.target.value);
    };
    byId('btnConfirmButtonWorkbook').onclick = () => {
        if (assignment?.upload) linkSheet({ action: 'stage', source_sheet: byId('buttonWorkbookSheet').value }, assignment.upload);
    };
    byId('sheetButtonDescriptionEnabled').onchange = async event => {
        const context = assignment;
        if (!valid(context)) return;
        const enabled = event.target.checked;
        busy(sheetModal, true);
        try {
            const previous = await request(context.marker.details_url);
            if (!valid(context)) return;
            const result = await request(context.marker.details_url, {
                name: previous.name, color: previous.color, show_description: enabled,
            });
            if (!valid(context)) return;
            Object.assign(context.marker, result.button);
            window.projectWorkspace.dirty();
            message(sheetModal, (enabled ? 'Descripción activada.' : 'Descripción desactivada. Sus datos se conservan.')
                + (context.plan.auto_save ? '' : ' Pulsa «Guardar plano» para publicarlo.'));
        } catch (error) {
            if (valid(context)) {
                event.target.checked = context.marker.show_description === true;
                message(sheetModal, error.message, true);
            }
        } finally { if (valid(context)) busy(sheetModal, false); }
    };
    async function editButtonOption(mode) {
        const context = assignment;
        if (!valid(context)) return;
        await hide(sheetModal);
        if (!valid(context)) return;
        if (context.kind === 'pdf') window.pdfWorkflow.editButtonDetails(context.marker, mode);
        else window.planWorkflow.editButtonDetails(mode);
    }
    byId('btnButtonNameOptions').onclick = () => editButtonOption('name');
    byId('btnChangeButtonSector').onclick = async () => {
        const context = assignment;
        if (!valid(context) || !context.marker.can_edit || !context.plan.permissions?.can_change_plan) return;
        const selection = byId('buttonSector').value;
        const sector_id = selection === 'none' ? '' : selection;
        if (sector_id === context.marker.sector_id) return;
        await hide(sheetModal);
        if (!valid(context)) return;
        const workspace = active();
        const placementError = window.planSectors.placementError(sector_id, context.marker);
        try {
            if (placementError) {
                await workspace.setMode('add', {sector_id, reassignButtonId: context.marker.id});
            } else {
                await workspace.moveButton(context.marker.id, {sector_id});
            }
        } catch (error) {
            window.projectWorkspace.reportStatus(error.message, true);
        }
    };
    byId('btnButtonAppearanceOptions').onclick = () => editButtonOption('appearance');
    byId('btnButtonDetailsOptions').onclick = () => editButtonOption('description');
    byId('btnButtonMaintenanceOptions').onclick = () => editButtonOption('maintenance');
    async function copyButton(context, marker, dialog = null) {
        if (!marker || !valid(context) || !context.plan.permissions?.can_copy_button || active().isBusy?.() || window.planSectors?.editing) return;
        if (window.planDisplay && !(await window.planDisplay.flush())) return;
        if (!valid(context)) return;
        const name = marker.label || marker.name || window.projectWorkspace.selected?.name || 'Botón';
        const info = [marker.category_name, marker.source_sheet || marker.sheet_name].filter(Boolean).join(' · ');
        if (!(await window.confirmAppAction('Copiar botón',
            `¿Copiar «${name}»${info ? ` (${info})` : ''}? Se copiarán su ficha, descripción y apariencia.`, 'Copiar botón'))) return;
        if (dialog) await hide(dialog);
        if (!valid(context)) return;
        const options = context.plan.sectors?.length || marker.maintenance_required || appState.user?.permissions?.can_administer
            ? await newButtonOptions(marker)
            : { origin: 'copy', copy_button_id: marker.id };
        if (options && valid(context)) await active().setMode('add', options);
    }
    byId('btnCopyPlanButton').onclick = () => copyButton(assignment, assignment?.marker, sheetModal);
    function copySelectedButton() {
        const context = target();
        if (!context) return;
        const buttons = context.kind === 'pdf' ? context.plan.markers : context.plan.motors;
        return copyButton(context, buttons.find(button => button.id === window.projectWorkspace.selected?.buttonId));
    }
    byId('btnAddPlanListing').onclick = () => {
        byId('planListingOptions').hidden = false;
        byId('btnAddPlanListing').hidden = true;
    };
    byId('btnDefaultPlanListing').onclick = () => changeListing({ action: 'add' });
    byId('btnImportPlanListing').onclick = () => {
        savePickerContext('plan-listing');
        byId('planListingFileInput').click();
    };
    byId('planListingFileInput').onchange = event => { clearPickerContext(); const file = event.target.files[0]; event.target.value = ''; if (file) previewListing(file); };
    byId('planListingFileInput').addEventListener('cancel', clearPickerContext);
    byId('btnConfirmPlanListing').onclick = () => {
        if (listingTarget?.upload) changeListing({ action: 'import', source_sheet: byId('planListingSourceSheet').value }, listingTarget.upload);
    };
    byId('btnChangePrimaryListing').onclick = () => { const sheet = byId('planPrimaryListingSheet').value; if (sheet) changeListing({ action: 'set_primary', sheet }); };
    byId('btnAddExistingListing').onclick = () => { const sheet = byId('planAdditionalListingSheet').value; if (sheet) changeListing({ action: 'add_sheet', sheet }); };
    byId('planListingRename').onsubmit = event => {
        event.preventDefault();
        const listingId = byId('planListingRename').dataset.listingId;
        if (listingId) changeListing({ action: 'rename', listing_id: Number(listingId), name: byId('planListingName').value.trim() });
    };
    byId('btnCancelListingRename').onclick = () => {
        byId('planListingRename').hidden = true;
        delete byId('planListingRename').dataset.listingId;
        message(listingsModal, '');
    };
    async function restorePicker(context, file, { cancelled = false } = {}) {
        const current = active();
        if (!current?.plan || !context) return false;
        if (context.pickerKind === 'button-assign') {
            const buttons = current.kind === 'pdf' ? current.plan.markers : current.plan.motors;
            const marker = buttons?.find(item => item.id === context.markerId) || buttons?.find(item => item.id === context.selectedMarkerId);
            if (!marker) return false;
            await assign(current.kind, current.plan, marker);
            if (file && assignment?.marker?.id === marker.id) await previewButtonFile(file);
            else if (cancelled && assignment?.marker?.id === marker.id) message(sheetModal, 'No se seleccionó ningún archivo.');
            return true;
        }
        if (context.pickerKind === 'new-button') {
            const targetPlanId = current.plan.id;
            const targetKind = current.kind;
            let resolveReady;
            const modalReady = new Promise(resolve => { resolveReady = resolve; });
            const optionsPromise = newButtonOptions(null, {
                form: context.form || null,
                file,
                cancelled,
                onReady: () => resolveReady(),
            });
            optionsPromise.then(async chosen => {
                if (!chosen) return;
                const live = active();
                if (!live || live.kind !== targetKind || live.plan?.id !== targetPlanId) return;
                await live.setMode('add', chosen);
            }).catch(error => {
                window.projectWorkspace?.reportError?.(error?.message || 'No se pudo preparar la colocación del botón.');
            });
            await Promise.race([modalReady, optionsPromise]);
            return true;
        }
        if (context.pickerKind === 'plan-workbook') {
            await manage();
            if (file && bookTarget) await replaceWorkbook(undefined, file);
            return true;
        }
        if (context.pickerKind === 'plan-listing') {
            await listings();
            if (file && listingTarget) await previewListing(file);
            return true;
        }
        return false;
    }

    window.planExcel = { manage, assign, listings, openListings, newButtonOptions, restorePicker, sourceSelected, copySelectedButton,
        handlePickedMarker, clearMinimizedDraft, syncResumePill,
        get pickingColor() { return Boolean(colorPickState); },
        createButton(url, position, { file, ...options }) {
            const values = Object.fromEntries(Object.entries(options).filter(([, value]) => value !== undefined));
            return request(url, { ...position, ...values }, file);
        },
        reset() {
            clearPickerContext();
            epoch++; bookTarget = assignment = listingTarget = null;
            maintenanceAssignmentCache = { userId: null, data: null, at: 0 };
            if (colorPickState) {
                colorPickState = null;
                stopColorPickUi();
            }
            minimizedDraft = null;
            draftAssignmentReady = false;
            resumePill.hidden = true;
            newButton?.resolve(null);
            newButton = null;
            for (const dialog of [bookModal, sheetModal, listingsModal, newButtonModal]) dialog.controller.hide();
        },
    };
})();
