/* Saved motors are named originals. Buttons always use separate working copies. */
(() => {
    const byId = (id) => document.getElementById(id);
    const view = byId('viewSavedMotors');
    const onDevice = Boolean(window.planosNative);
    let target = null, registerContext = null, searchTimer = null, epoch = 0, pickerEpoch = 0, pickerNextOffset = null, nextOffset = null, canManage = false, refreshTimer;
    const registerModal = document.createElement('div');
    registerModal.className = 'modal fade motor-register-modal';
    registerModal.tabIndex = -1;
    registerModal.id = 'motorRegisterDialog';
    registerModal.setAttribute('aria-labelledby', 'motorRegisterTitle');
    registerModal.innerHTML = `<div class="modal-dialog modal-dialog-centered"><form id="motorRegisterForm" class="modal-content">
      <div class="modal-header"><h2 id="motorRegisterTitle" class="modal-title fs-5">Guardar pieza</h2><button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Cerrar"></button></div>
      <div class="modal-body"><p class="small text-muted">Se conservará la ficha original para incorporarla a otros planos.</p>
      <label for="motorRegisterName" class="form-label">Nombre de la pieza</label><input id="motorRegisterName" class="form-control" maxlength="120" required autocomplete="off">
      <div><label for="pieceRegisterCategory" class="form-label mt-2">Categoría</label><select id="pieceRegisterCategory" class="form-select" required></select></div>
      <p id="motorRegisterStatus" class="small text-danger mt-2" role="status"></p></div>
      <div class="modal-footer"><button type="button" class="btn btn-outline-secondary" data-bs-dismiss="modal">Cancelar</button><button type="submit" id="btnConfirmRegisterMotor" class="btn btn-success">Guardar pieza</button></div></form></div>`;
    document.body.append(registerModal);
    const registerController = new bootstrap.Modal(registerModal);
    registerModal.addEventListener('keydown', (event) => event.stopPropagation());
    registerModal.addEventListener('hidden.bs.modal', () => { registerContext = null; });
    registerModal.addEventListener('shown.bs.modal', () => byId('motorRegisterName').focus());

    const picker = document.createElement('div');
    picker.className = 'modal fade';
    picker.tabIndex = -1;
    picker.id = 'savedMotorPicker';
    picker.setAttribute('aria-labelledby', 'savedMotorPickerTitle');
    picker.innerHTML = `<div class="modal-dialog modal-dialog-centered modal-dialog-scrollable"><div class="modal-content">
      <div class="modal-header"><h2 id="savedMotorPickerTitle" class="modal-title fs-5">Importar pieza guardada</h2><button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Cerrar"></button></div>
      <div class="modal-body"><p id="savedMotorPickerStatus" class="small" role="status"></p><input type="search" id="savedMotorPickerSearch" class="form-control mb-2" placeholder="Buscar por nombre" aria-label="Buscar pieza guardada"><div id="savedMotorPickerList" class="saved-motors-list"></div><button type="button" id="btnMoreSavedMotorPicker" class="btn btn-outline-secondary btn-sm w-100 mt-2" hidden>Cargar más</button></div></div></div>`;
    document.body.append(picker);
    const pickerController = new bootstrap.Modal(picker);

    async function request(url, options = {}) {
        const headers = new Headers(options.headers || {});
        if (options.method && options.method !== 'GET') headers.set('X-CSRFToken', csrfToken());
        const response = await fetch(url, { credentials: 'same-origin', cache: 'no-store', ...options, headers });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            if (response.status === 401) window.appAuth?.expire();
            const error = new Error(data.error || 'No se pudo completar la operación con la pieza.');
            error.data = data;
            error.status = response.status;
            throw error;
        }
        return data;
    }
    const post = (url, data) => request(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) });

    function card(record, pickerMode = false) {
        const row = document.createElement('article');
        row.className = 'saved-motor-card';
        row.dataset.pieceId = record.id;
        const title = document.createElement('strong');
        title.textContent = record.name;
        const meta = document.createElement('small');
        const storage = record.cloud_status === 'synced' ? 'Disponible en la nube' : onDevice ? 'Guardado en este dispositivo' : 'Guardado en este PC · Subida pendiente';
        meta.textContent = `${record.category_name || 'Sin categoría'} · ${storage}`;
        const actions = document.createElement('div');
        actions.className = 'saved-motor-actions';
        const open = document.createElement('button');
        open.type = 'button';
        open.className = 'btn btn-sm btn-outline-success';
        open.textContent = 'Ver ficha';
        open.onclick = async () => {
            if (pickerMode) {
                picker.addEventListener('hidden.bs.modal', () => window.workbookEditor.open({ ...record.workbook, context: 'saved-piece' }), { once: true });
                pickerController.hide();
            } else await window.workbookEditor.open({ ...record.workbook, context: 'saved-piece' });
        };
        actions.append(open);
        if (canManage) {
            const edit=document.createElement('button'); edit.type='button'; edit.className='btn btn-sm btn-outline-primary'; edit.textContent='Modificar';
            edit.onclick=async () => {
                if (!(await window.workbookEditor.requestClose())) return;
                edit.disabled=true;
                try {
                    const result=await post(record.edit_url);
                    if (pickerMode) {
                        picker.addEventListener('hidden.bs.modal',()=>window.workbookEditor.open(result.workbook),{once:true});pickerController.hide();
                    } else await window.workbookEditor.open(result.workbook);
                } catch(error) { byId(pickerMode?'savedMotorPickerStatus':'savedMotorsStatus').textContent=error.message; }
                finally { edit.disabled=false; }
            };
            const remove=document.createElement('button'); remove.type='button'; remove.className='btn btn-sm btn-outline-danger'; remove.textContent='Eliminar';
            remove.onclick=async () => {
                if (!(await window.confirmAppAction('Eliminar pieza',
                    `¿Eliminar «${record.name}» ${onDevice ? 'de este dispositivo' : 'del catálogo compartido'}? Las fichas ya incorporadas a los planos conservarán sus copias.`,
                    'Eliminar pieza', { danger: true }))) return;
                remove.disabled=true; edit.disabled=true;
                try {
                    await post(record.delete_url,{revision:record.workbook.revision});
                    row.remove();
                    if (pickerMode) await refreshPicker(); else await refresh();
                    document.dispatchEvent(new CustomEvent('piece-library:changed'));
                } catch(error) { byId(pickerMode?'savedMotorPickerStatus':'savedMotorsStatus').textContent=error.message; }
                finally { remove.disabled=false;edit.disabled=false; }
            };
            actions.append(edit,remove);
        }
        if (pickerMode) {
            const use = document.createElement('button');
            use.type = 'button';
            use.className = 'btn btn-sm btn-success';
            use.textContent = 'Usar en botón seleccionado';
            use.disabled = !target;
            use.onclick = () => useRecord(record, pickerMode, use);
            actions.append(use);
        }
        row.append(title, meta, actions);
        return row;
    }

    async function refresh(append = false, savedPiece = null) {
        const list = byId('savedMotorsList');
        const status = byId('savedMotorsStatus');
        const more = byId('btnMoreSavedMotors');
        if (append && (nextOffset === null || more.disabled)) return;
        const version = ++epoch;
        const offset = append ? nextOffset || 0 : 0;
        const savedMessage = savedPiece ? `Pieza «${savedPiece.name}» guardada. ` : '';
        more.disabled = true;
        status.textContent = savedMessage + 'Cargando piezas…';
        if (!append) list.replaceChildren();
        if (savedPiece) list.append(card(savedPiece));
        try {
            const data = await request(`/api/piece-library/?q=${encodeURIComponent(byId('savedMotorsSearch').value)}&offset=${offset}`);
            if (version !== epoch || !appState.user) return;
            canManage = data.can_manage === true;
            byId('btnImportMotorRecord').hidden = !canManage;
            if (savedPiece) {
                list.replaceChildren(card(data.pieces.find(record => record.id === savedPiece.id) || savedPiece));
            }
            const visibleIds = new Set([...list.children].map(row => row.dataset.pieceId));
            for (const record of data.pieces) {
                if (!visibleIds.has(String(record.id))) list.append(card(record));
            }
            nextOffset = data.next_offset;
            more.hidden = nextOffset === null;
            status.textContent = savedMessage + (data.total ? `${data.total} piezas guardadas` : 'Todavía no hay piezas guardadas. Rellene una ficha y use Guardar pieza, o importe una ficha del dispositivo.');
            if (data.pending_deletions) status.textContent += ' Eliminando piezas de la nube y la base de datos…';
            if (data.cloud_error) status.textContent += ' '+data.cloud_error;
            clearTimeout(refreshTimer);
            if (!onDevice && (data.pending_deletions || data.pieces.some(item=>item.cloud_status !== 'synced'))) refreshTimer=setTimeout(()=>{
                if (view.classList.contains('active') && !window.workbookEditor.visible) refresh();
            },5000);
        } catch (error) { if (version === epoch) status.textContent = savedMessage + error.message; }
        finally { if (version === epoch) more.disabled = false; }
    }

    async function refreshPicker(append = false) {
        const version = ++pickerEpoch;
        const offset = append ? pickerNextOffset || 0 : 0;
        const moreBtn = byId('btnMoreSavedMotorPicker');
        byId('savedMotorPickerStatus').textContent = target ? `Se vinculará la hoja de motor a ${target.name}.` : 'Seleccione un botón del plano para asignarle una pieza.';
        try {
            const data = await request(`/api/piece-library/?q=${encodeURIComponent(byId('savedMotorPickerSearch').value)}&offset=${offset}`);
            if (version !== pickerEpoch) return;
            canManage = data.can_manage === true;
            const list = byId('savedMotorPickerList');
            if (!append) list.replaceChildren();
            const visibleIds = new Set([...list.children].map(row => row.dataset.pieceId));
            for (const record of data.pieces) {
                if (!visibleIds.has(String(record.id))) list.append(card(record, true));
            }
            pickerNextOffset = data.next_offset ?? null;
            if (moreBtn) moreBtn.hidden = pickerNextOffset === null;
            if (!append && !data.pieces.length) byId('savedMotorPickerStatus').textContent = 'No se encontraron piezas guardadas.';
        } catch (error) {
            if (version === pickerEpoch) byId('savedMotorPickerStatus').textContent = error.message;
        }
    }

    async function chooseForTarget() {
        if (!(await window.workbookEditor.requestClose())) return;
        byId('savedMotorPickerSearch').value = '';
        pickerNextOffset = null;
        pickerController.show();
        refreshPicker();
    }

    async function useRecord(record, pickerMode, triggerButton = null) {
        const selected = target;
        if (!selected) return;
        const status = byId(pickerMode ? 'savedMotorPickerStatus' : 'savedMotorsStatus');
        status.textContent = 'Vinculando la hoja de la pieza…';
        if (triggerButton) triggerButton.disabled = true;
        try {
            const result = await post(selected.assign_url, { saved_piece_id: record.id });
            const workbook = selected.apply(result);
            if (!workbook) return;
            if (pickerMode) {
                picker.addEventListener('hidden.bs.modal', () => window.workbookEditor.open(workbook), { once: true });
                pickerController.hide();
            } else await window.workbookEditor.open(workbook);
        } catch (error) { status.textContent = error.message; }
        finally { if (triggerButton) triggerButton.disabled = !target; }
    }

    async function registerCurrent(editor) {
        if (registerContext || editor.busy || !editor.visible || !editor.canSavePiece) return;
        if (editor.context === 'piece-import') return saveNewPiece(editor);
        editor.commitAll();
        if (editor.hasUnsavedChanges && !(await editor.save())) return;
        if (!editor.visible || !editor.canSavePiece) return;
        if (!editor.pieceEdit && (editor.pieceRegistration || editor.metadata.motor_registration)?.registered) {
            editor.setStatus('Esta pieza ya existe en Piezas guardadas.');
            return;
        }
        const context = registerContext = { editor, epoch: editor.epoch, id: editor.metadata.id, revision: editor.metadata.revision, sheet: editor.sheet, category:editor.pieceCategoryId, edit:editor.pieceEdit };
        byId('motorRegisterName').value = editor.pieceDraftName || (editor.context !== 'piece-import' ? target?.name : null) || editor.metadata.name.replace(/\.xlsx$/i, '');
        try { await fillCategories(byId('pieceRegisterCategory'), context.category); }
        catch(error) { registerContext=null; editor.setStatus(error.message,'error'); return; }
        if (registerContext !== context || !editor.visible || editor.epoch !== context.epoch) {
            if (registerContext === context) registerContext = null;
            return;
        }
        byId('motorRegisterStatus').textContent = '';
        registerController.show();
        [...document.querySelectorAll('.modal-backdrop')].at(-1)?.classList.add('motor-register-backdrop');
    }

    async function saveNewPiece(editor) {
        const name = editor.pieceNameInput.value.trim();
        if (!name) {
            editor.setStatus('Indique el nombre de la pieza.', 'error');
            editor.pieceNameInput.focus();
            return;
        }
        const current = editor.epoch;
        editor.commitAll();
        if (editor.hasUnsavedChanges && !(await editor.save())) return;
        if (editor.epoch !== current || !editor.visible) return;
        editor.setBusy(true);
        editor.setStatus('Guardando pieza en el catálogo…');
        try {
            const { piece } = await post('/api/piece-library/register/', {
                workbook_id: editor.metadata.id,
                revision: editor.metadata.revision,
                sheet: editor.sheet,
                name,
                category_id: editor.pieceCategoryId,
            });
            if (editor.epoch === current) {
                editor.setBusy(false);
                editor.close(true);
                showSavedPiece(piece);
            }
        } catch (error) {
            if (editor.epoch === current) editor.setStatus(error.message, 'error');
        } finally {
            if (editor.epoch === current) editor.setBusy(false);
        }
    }

    byId('motorRegisterForm').addEventListener('submit', async (event) => {
        event.preventDefault();
        const context = registerContext;
        if (!context) return;
        byId('btnConfirmRegisterMotor').disabled = true;
        byId('motorRegisterStatus').textContent = 'Guardando pieza…';
        try {
            const result = await post(context.edit?.update_url || '/api/piece-library/register/', { workbook_id: context.id, revision: context.revision, sheet: context.sheet,
                piece_revision:context.edit?.revision, category_id:byId('pieceRegisterCategory').value, name: byId('motorRegisterName').value });
            if (context.edit && context.editor.visible && context.editor.epoch === context.epoch) {
                context.editor.pieceEdit.revision=result.piece.workbook.revision;
                context.editor.pieceUnpublished=false;
                context.editor.pieceDraftName=result.piece.name;
                context.editor.pieceCategoryId=result.piece.category_id;
                context.editor.applyPermissions();context.editor.updatePending();
                context.editor.setStatus('Pieza actualizada en este dispositivo.', 'success');
            }
            if (context.editor.visible && context.editor.epoch === context.epoch && result.workbook) {
                context.editor.metadata = result.workbook;
                context.editor.applyPermissions();
                context.editor.setStatus(`Pieza «${result.piece.name}» guardada en este dispositivo.`, 'success');
                context.editor.notifySaved(result.workbook);
            }
            registerController.hide();
            if (view.classList.contains('active')) {
                byId('savedMotorsSearch').value = '';
                refresh();
            }
            document.dispatchEvent(new CustomEvent('piece-library:changed'));
        } catch (error) {
            byId('motorRegisterStatus').textContent = error.message;
            if (error.data?.existing && context.editor.metadata) {
                context.editor.metadata.motor_registration = { is_motor: true, registered: true, name: error.data.existing.name, can_register: false, has_data: true };
                context.editor.applyPermissions();
            }
        } finally { byId('btnConfirmRegisterMotor').disabled = false; }
    });

    byId('btnSavedMotors').addEventListener('click', () => {
        if (!appState.user) return;
        switchView(view);
        refresh();
    });
    byId('btnSavedMotorsBack').addEventListener('click', () => switchView(viewMainMenu));
    byId('savedMotorsSearch').addEventListener('input', () => { clearTimeout(searchTimer); searchTimer = setTimeout(() => refresh(), 180); });
    byId('savedMotorPickerSearch').addEventListener('input', () => { clearTimeout(searchTimer); searchTimer = setTimeout(() => refreshPicker(), 180); });
    byId('btnMoreSavedMotorPicker')?.addEventListener('click', () => refreshPicker(true));
    byId('btnMoreSavedMotors').addEventListener('click', () => refresh(true));
    const create = document.createElement('div');
    create.className = 'modal';
    create.tabIndex = -1;
    create.setAttribute('aria-labelledby', 'pieceCreateTitle');
    create.innerHTML = `<div class="modal-dialog modal-dialog-centered modal-dialog-scrollable"><div class="modal-content"><div class="modal-header"><h2 id="pieceCreateTitle" class="modal-title fs-5">Añadir pieza</h2><button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Cerrar"></button></div><div class="modal-body">
      <fieldset id="pieceCreateFields">
      <label class="form-label" for="pieceCreateName">Nombre</label><input id="pieceCreateName" class="form-control mb-2" maxlength="120">
      <label class="form-label" for="pieceCreateCategory">Categoría</label><select id="pieceCreateCategory" class="form-select mb-3"></select>
      <div class="d-flex flex-wrap gap-2">
        <button type="button" id="pieceCreateBlank" class="btn btn-outline-success">Formato predeterminado</button>
        <button type="button" id="pieceCreateImport" class="btn btn-success">Importar Excel o CSV</button>
        <button type="button" id="pieceCreateFromPlan" class="btn btn-outline-success" aria-controls="pieceCreatePlanOptions" aria-expanded="false">Guardar botón de un plano</button>
      </div>
      <div id="pieceCreatePlanOptions" class="mt-3" hidden>
        <label for="pieceCreatePlan" class="form-label">Plano</label><select id="pieceCreatePlan" class="form-select mb-2"></select>
        <label for="pieceCreatePlanButton" class="form-label">Botón con ficha de Excel</label><select id="pieceCreatePlanButton" class="form-select mb-3" disabled></select>
        <button type="button" id="pieceCreateSavePlanButton" class="btn btn-success" disabled>Guardar pieza</button>
      </div>
      <p id="pieceCreateFile" class="small text-break mt-3 mb-2" hidden></p>
      <div id="pieceCreateSheetOptions" class="mb-3" hidden><label class="form-label" for="pieceCreateSheet">Hoja que se guardará</label><select id="pieceCreateSheet" class="form-select"></select></div>
      <button type="button" id="pieceCreateSave" class="btn btn-success" hidden>Guardar pieza</button>
      </fieldset>
      <p id="pieceCreateStatus" class="small mt-2" role="status"></p></div></div></div>`;
    document.body.append(create);
    const createController = new bootstrap.Modal(create);
    const createFields = byId('pieceCreateFields');
    const createStatus = byId('pieceCreateStatus');
    const createCategory = byId('pieceCreateCategory');
    const createSheet = byId('pieceCreateSheet');
    const createFile = byId('pieceCreateFile');
    const createPlan = byId('pieceCreatePlan');
    const createPlanButton = byId('pieceCreatePlanButton');
    const savePlanButton = byId('pieceCreateSavePlanButton');
    const recordFileInput = byId('motorRecordFileInput');
    let creation = null;
    create.addEventListener('hide.bs.modal', event => {
        if (creation?.busy) event.preventDefault();
    });
    create.addEventListener('hidden.bs.modal', () => { creation = null; });
    function categoryControls(select) {
        if (!select) return;
        const box = document.createElement('details');
        box.className = 'border rounded p-2 mb-3';
        box.hidden = true;
        const summary = document.createElement('summary'); summary.textContent = 'Crear categoría';
        const label = document.createElement('label'); label.textContent = 'Nombre de la categoría'; label.className = 'form-label small mt-2';
        const input = document.createElement('input'); input.type = 'text'; input.maxLength = 80; input.className = 'form-control mb-2';
        input.id = select.id + 'NewName'; label.htmlFor = input.id;
        const maintenance = document.createElement('select');
        maintenance.id = select.id + 'NewMaintenance';
        maintenance.className = 'form-select mb-2';
        maintenance.append(new Option('Sí', 'yes'), new Option('No', 'no'));
        const maintenanceLabel = document.createElement('label');
        maintenanceLabel.htmlFor = maintenance.id;
        maintenanceLabel.className = 'form-label small';
        maintenanceLabel.textContent = 'Mantención obligatoria';
        const save = document.createElement('button'); save.type = 'button'; save.className = 'btn btn-sm btn-success'; save.textContent = 'Crear categoría';
        const feedback = document.createElement('p'); feedback.className = 'small mt-2 mb-0'; feedback.setAttribute('role', 'status');
        box.append(summary, label, input, maintenanceLabel, maintenance, save, feedback); select.after(box);
        const modal = select.closest('.modal');
        modal?.addEventListener('show.bs.modal', () => {
            box.hidden = !appState.user?.permissions?.can_create_category;
            box.open = false; input.value = ''; maintenance.value = 'yes'; feedback.textContent = '';
        });
        save.onclick = async () => {
            if (!input.value.trim()) { feedback.textContent = 'Ingrese el nombre de la categoría.'; input.focus(); return; }
            save.disabled = true;
            try {
                const category = await post('/api/administration/categories/', {
                    name: input.value.trim(), maintenance_required: maintenance.value === 'yes',
                });
                if (![...select.options].some(option => option.value === category.id)) {
                    select.append(window.buttonMaintenanceForm.categoryOption(category));
                }
                select.value = category.id; select.dispatchEvent(new Event('change'));
                input.value = ''; feedback.textContent = 'Categoría creada.';
            } catch (error) { feedback.textContent = error.message; }
            finally { save.disabled = false; }
        };
    }
    categoryControls(createCategory);
    categoryControls(byId('newButtonCategory'));
    async function fillCategories(select, selected) {
        const data = await request('/api/piece-library/categories/');
        select.replaceChildren(new Option('Seleccione una categoría',''));
        for (const row of data.categories) select.append(new Option(row.name,row.id));
        select.value=selected || '';
    }
    function pieceDetails() {
        const name = byId('pieceCreateName').value.trim();
        const category = createCategory.value;
        if (!name || !category) throw new Error('Indique el nombre y la categoría.');
        return { name, category };
    }

    async function createTask(message, task, finish) {
        const current = creation;
        if (!current || current.busy) return;
        createFields.disabled = current.busy = true;
        createStatus.textContent = message;
        let result;
        try { result = await task(current); }
        catch (error) { if (creation === current) createStatus.textContent = error.message; }
        finally { if (creation === current) createFields.disabled = current.busy = false; }
        if (result && creation === current) finish?.(result);
    }

    async function saveImportedPiece(workbook, { name, category }) {
        if (!createSheet.value) throw new Error('Seleccione la hoja que desea guardar como pieza.');
        createStatus.textContent = 'Guardando pieza…';
        return post('/api/piece-library/register/', {
            workbook_id: workbook.id, revision: workbook.revision,
            sheet: createSheet.value, name, category_id: category,
        });
    }

    function showSavedPiece(piece) {
        clearTimeout(searchTimer);
        byId('savedMotorsSearch').value = '';
        refresh(false, piece);
        document.dispatchEvent(new CustomEvent('piece-library:changed'));
    }

    function finishImport({ piece }) {
        createController.hide();
        showSavedPiece(piece);
    }

    function displayImportedFile(file, sheets = []) {
        createFile.textContent = file?.name || '';
        createFile.hidden = !file;
        byId('pieceCreateSheetOptions').hidden = sheets.length < 2;
        byId('pieceCreateSave').hidden = !sheets.length;
        createSheet.replaceChildren(new Option('Seleccione una hoja', ''), ...sheets.map(sheet => new Option(sheet.name, sheet.name)));
        createSheet.value = sheets.length === 1 ? sheets[0].name : '';
    }

    function showPlanPicker(show) {
        byId('pieceCreatePlanOptions').hidden = !show;
        byId('pieceCreateFromPlan').setAttribute('aria-expanded', String(show));
    }

    function resetPlanButtons() {
        createPlanButton.replaceChildren(new Option('Seleccione un botón', ''));
        createPlanButton.disabled = savePlanButton.disabled = true;
    }

    byId('btnImportMotorRecord').addEventListener('click', () => {
        creation = { workbook: null, busy: false };
        byId('pieceCreateName').value = '';
        createCategory.replaceChildren();
        displayImportedFile();
        showPlanPicker(false);
        resetPlanButtons();
        createController.show();
        createTask('Cargando categorías…', async () => {
            await fillCategories(createCategory);
            createStatus.textContent = '';
        });
    });
    byId('pieceCreateBlank').onclick = () => {
        createTask('Abriendo formato predeterminado…', async () => {
            const { name, category } = pieceDetails();
            const { workbook } = await post('/api/piece-library/import/', { blank: true, category_id: category });
            return { ...workbook, context: 'piece-import', piece_name: name, piece_category_id: category };
        }, workbook => {
            createController.hide();
            window.workbookEditor.open(workbook);
        });
    };
    byId('pieceCreateImport').onclick = () => {
        try { pieceDetails(); recordFileInput.click(); }
        catch (error) { createStatus.textContent = error.message; }
    };
    byId('pieceCreateSave').onclick = () => {
        createTask('Guardando pieza…', current => saveImportedPiece(current.workbook, pieceDetails()), finishImport);
    };
    byId('pieceCreateFromPlan').onclick = () => {
        createTask('Cargando planos…', async current => {
            current.workbook = null;
            displayImportedFile();
            showPlanPicker(true);
            createPlan.replaceChildren(new Option('Seleccione un plano', ''));
            resetPlanButtons();
            const { plans } = await request('/api/piece-library/plans/');
            current.plans = plans;
            plans.forEach((plan, index) => createPlan.append(new Option(`${plan.name} · ${plan.kind.toUpperCase()}`, index)));
            createStatus.textContent = plans.length ? '' : 'No hay planos guardados con permiso de edición total.';
        });
    };
    createPlan.onchange = () => {
        resetPlanButtons();
        const plan = creation?.plans?.[createPlan.value];
        if (!plan) { createStatus.textContent = ''; return; }
        createTask('Cargando botones…', async current => {
            const { buttons } = await request(plan.buttons_url);
            current.buttons = buttons;
            for (const button of buttons) {
                const page = button.page ? ` · Pág. ${button.page}` : '';
                createPlanButton.append(new Option(`${button.number}. ${button.name}${page}`, button.id));
            }
            createPlanButton.disabled = !buttons.length;
            createStatus.textContent = buttons.length ? '' : 'Este plano no tiene botones con ficha de Excel.';
        });
    };
    createPlanButton.onchange = () => {
        const button = creation?.buttons?.find(row => String(row.id) === createPlanButton.value);
        savePlanButton.disabled = !button;
        if (!button) return;
        const name = byId('pieceCreateName');
        if (!name.value.trim() || name.value === creation.suggestedName) name.value = button.name.slice(0, 120);
        creation.suggestedName = button.name.slice(0, 120);
        if (!createCategory.value || createCategory.value === creation.suggestedCategory) createCategory.value = button.category_id || '';
        creation.suggestedCategory = button.category_id || '';
    };
    savePlanButton.onclick = () => {
        createTask('Guardando ficha del botón…', current => {
            const { name, category } = pieceDetails();
            const plan = current.plans[createPlan.value];
            return post('/api/piece-library/register/', { name, category_id: category,
                plan_kind: plan.kind, plan_id: plan.id, plan_button_id: Number(createPlanButton.value) });
        }, finishImport);
    };
    recordFileInput.addEventListener('change', () => {
        const file = recordFileInput.files[0];
        recordFileInput.value = '';
        if (!file) return;
        createTask('Importando ficha…', async current => {
            const details = pieceDetails();
            current.workbook = null;
            showPlanPicker(false);
            displayImportedFile();
            const body = new FormData();
            body.append('category_id', details.category);
            body.append('file', await window.workbookFields.normalizeUpload(file));
            if (creation !== current) return;
            const { workbook } = await request('/api/piece-library/import/', { method: 'POST', body });
            if (creation !== current) return;
            const sheets = workbook.sheets.filter(sheet => !['hidden', 'veryHidden'].includes(sheet.state));
            if (!sheets.length) throw new Error('El archivo debe tener al menos una hoja visible.');
            current.workbook = workbook;
            displayImportedFile(file, sheets);
            if (sheets.length === 1) return saveImportedPiece(workbook, details);
            createStatus.textContent = '';
        }, finishImport);
    });

    const replacementInput=document.createElement('input'); replacementInput.type='file'; replacementInput.accept='.xlsx,.csv'; replacementInput.hidden=true;
    document.body.append(replacementInput);
    let replacementContext=null;
    replacementInput.addEventListener('change',async () => {
        const file=replacementInput.files[0], context=replacementContext; replacementInput.value=''; replacementContext=null;
        const editor=window.workbookEditor;
        if (!file || !context || !editor.visible || editor.epoch !== context.epoch) return;
        if (!(await window.confirmAppAction('Reemplazar ficha',
            `Importar «${file.name}» reemplazará la ficha que está editando y descartará los cambios sin guardar. Al guardar la pieza, solo se conservará la hoja que seleccione.`,
            'Reemplazar ficha', { danger: true }))) return;
        if (!editor.visible || editor.epoch !== context.epoch || editor.busy) return;
        editor.setBusy(true);editor.setStatus('Abriendo el archivo de reemplazo…');
        try {
            const body=new FormData();
            if (context.category) body.append('category_id',context.category);
            body.append('file',await window.workbookFields.normalizeUpload(file));
            const result=await request('/api/piece-library/import/',{method:'POST',body});
            if (!editor.visible || editor.epoch !== context.epoch) return;
            editor.close(true);
            await editor.open({...result.workbook,context:'piece-edit',piece_edit:context.edit,piece_name:context.name,piece_category_id:context.category,piece_unpublished:true});
            editor.setStatus('Seleccione la hoja que desea conservar y pulse Guardar pieza. Las demás hojas no se incorporarán al catálogo.');
        } catch(error) {editor.setStatus(error.message,'error');}
        finally {if(editor.epoch===context.epoch) editor.setBusy(false);}
    });

    window.pieceLibrary = {
        registerCurrent, chooseForTarget,
        replaceCurrent(editor) {
            if (!editor.pieceEdit || editor.busy) return;
            replacementContext={epoch:editor.epoch,edit:{...editor.pieceEdit},category:editor.pieceCategoryId,name:editor.pieceDraftName};
            replacementInput.click();
        },
        setTarget(value) { target = value; },
        reset() {
            epoch++; clearTimeout(refreshTimer); target = null; registerContext = null; replacementContext = null;
            creation = null; createFields.disabled = false; createController.hide();
            registerController.hide(); pickerController.hide(); byId('savedMotorsList').replaceChildren();
        },
    };
})();
