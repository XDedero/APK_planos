/* Show the button's maintenance and description before opening its workbook. */
(() => {
    const dialog = document.createElement('div');
    dialog.id = 'buttonDetailsModal';
    dialog.className = 'modal fade button-details';
    dialog.tabIndex = -1;
    dialog.setAttribute('aria-labelledby', 'buttonDetailsTitle');
    dialog.innerHTML = `
      <div class="modal-dialog modal-dialog-centered modal-dialog-scrollable">
        <div class="modal-content rounded-4 shadow">
          <div class="modal-header">
            <div class="min-w-0"><h2 class="modal-title fs-5 text-break" id="buttonDetailsTitle">Descripción del botón</h2>
            <p id="buttonDetailsCategory" class="small text-secondary mb-0"></p></div>
            <button type="button" class="btn-close" data-bs-dismiss="modal" aria-label="Cerrar descripción"></button>
          </div>
          <div class="modal-body">
            <div id="buttonDetailsAppearance" class="mb-3" hidden>
              <div id="buttonDetailsNameSection">
              <label class="form-label" for="buttonDetailsName">Nombre del botón <small class="text-muted">(opcional)</small></label>
              <input type="text" class="form-control mb-2" id="buttonDetailsName" maxlength="120">
              <p class="small text-muted">Deja el nombre vacío para mostrar el número del botón.</p>
              </div>
              <div id="buttonDetailsDescriptionSection" class="form-check form-switch mb-2">
                <input type="checkbox" class="form-check-input" id="buttonDetailsEnabled">
                <label class="form-check-label" for="buttonDetailsEnabled">Mostrar descripción al abrir el botón</label>
              </div>
              <div id="buttonDetailsColorSection"><div class="d-flex align-items-center gap-2 flex-wrap">
                <input type="checkbox" class="form-check-input mt-0" id="buttonDetailsCustomColor">
                <label for="buttonDetailsCustomColor">Color personalizado</label>
                <input type="color" class="form-control form-control-color" id="buttonDetailsColor" aria-label="Color del botón" value="${defaultPlanButtonColor}">
              </div></div>
            </div>
            <div id="buttonDetailsMaintenanceEditor" hidden>
              ${window.buttonMaintenanceForm.fields('buttonDetails')}
              ${window.buttonMaintenanceForm.assignmentFields('buttonDetails')}
              <button type="button" class="btn btn-outline-secondary btn-sm mb-3" id="buttonDetailsClearMaintenance">Quitar programación</button>
              <fieldset class="border rounded p-3 mb-3" id="buttonDetailsDefects">
                <legend class="float-none w-auto px-1 mb-2 fs-6">Desperfectos <small class="text-muted">(opcional)</small></legend>
                <p class="small text-secondary mb-2">Una urgencia mayor a 7,0 alerta al administrador principal. Puedes avisar también a un usuario con cualquier nivel de urgencia.</p>
                <div id="buttonDetailsDefectRows"></div>
                <button type="button" class="btn btn-outline-secondary btn-sm" id="buttonDetailsAddDefect">Añadir desperfecto</button>
              </fieldset>
              <template id="buttonDetailsDefectRow">
                <div class="border rounded p-2 mb-2">
                  <div class="row g-2">
                    <label class="col-12 col-sm-6">Pieza
                      <input class="form-control form-control-sm" name="key" maxlength="100" required>
                    </label>
                    <label class="col-12 col-sm-6">Urgencia (1 a 10)
                      <input type="number" class="form-control form-control-sm" name="urgency" min="1" max="10" step="any" required>
                    </label>
                    <label class="col-12">Desperfecto
                      <textarea class="form-control form-control-sm" name="value" maxlength="2000" rows="2" required></textarea>
                    </label>
                    <label class="col-12">Avisar a un usuario (opcional)
                      <select class="form-select form-select-sm" name="recipient"></select>
                    </label>
                    <label class="col-12" data-repair-control hidden>
                      <input type="checkbox" class="form-check-input me-1" name="assign_repair">
                      Asignar el arreglo al usuario avisado
                    </label>
                    <span class="small text-secondary" data-repair-status hidden>Arreglo asignado · Pendiente de confirmación</span>
                  </div>
                  <button type="button" class="btn btn-outline-secondary btn-sm mt-2">Quitar desperfecto</button>
                </div>
              </template>
            </div>
            <p id="buttonDetailsMaintenanceStatus" class="alert alert-warning mb-3 py-2" role="status" hidden></p>
            <dl id="buttonDetailsMaintenanceSummary" class="button-details-list border rounded p-3 mb-3" hidden>
              <div><dt>Última mantención</dt><dd id="buttonDetailsLastMaintenance"></dd></div>
              <div><dt>Frecuencia</dt><dd id="buttonDetailsMaintenanceFrequency"></dd></div>
              <div id="buttonDetailsNextMaintenanceRow"><dt>Próxima mantención</dt><dd id="buttonDetailsNextMaintenance" class="fw-semibold"></dd></div>
            </dl>
            <section id="buttonDetailsMaintenanceResult" class="border rounded p-3 mb-3" hidden>
              <h3 class="h6 mb-2">Última mantención confirmada</h3>
              <p class="small mb-1"><strong id="buttonDetailsMaintenanceResultTitle"></strong> · <time id="buttonDetailsMaintenanceResultDate"></time></p>
              <p id="buttonDetailsMaintenanceResultDescription" class="small text-break mb-0" style="white-space: pre-wrap"></p>
              <div id="buttonDetailsMaintenanceResultParts" class="small mt-2" hidden></div>
            </section>
            <section id="buttonDetailsDefectSummary" class="border rounded p-3 mb-3" hidden>
              <h3 class="h6 mb-1">Desperfectos</h3>
              <dl class="button-details-list mb-0"></dl>
            </section>
            <div id="buttonDetailsRows"></div>
            <button type="button" class="btn btn-outline-secondary btn-sm mt-2" id="buttonDetailsAdd" hidden>Añadir descripción</button>
            <p id="buttonDetailsStatus" class="small mb-0" role="status"></p>
          </div>
          <div class="modal-footer justify-content-between">
            <div class="d-flex flex-wrap gap-2">
              <button type="button" class="btn btn-outline-secondary btn-sm" id="buttonDetailsEdit" hidden>Editar</button>
              <button type="button" class="btn btn-outline-secondary btn-sm" id="buttonDetailsEditMaintenance" hidden>Editar mantención</button>
              <button type="button" class="btn btn-success btn-sm" id="buttonDetailsSave" hidden>Guardar descripción</button>
              <button type="button" class="btn btn-outline-secondary btn-sm" id="buttonDetailsCancel" hidden>Cancelar</button>
              <button type="button" class="btn btn-outline-secondary btn-sm" id="buttonDetailsAssign" hidden>Asignar hoja</button>
            </div>
            <button type="button" class="btn btn-primary btn-sm" id="buttonDetailsExcel" disabled>Ver más detalles</button>
          </div>
        </div>
      </div>`;
    document.body.append(dialog);
    const modal = bootstrap.Modal.getOrCreateInstance(dialog);
    const byId = id => document.getElementById('buttonDetails' + id);
    const maintenanceForm = window.buttonMaintenanceForm.connect('buttonDetails');
    const assignmentForm = window.buttonMaintenanceForm.connectAssignment('buttonDetails');
    const controls = ['Edit', 'EditMaintenance', 'ClearMaintenance', 'Save', 'Cancel', 'Add', 'Assign', 'Excel'];
    const defectRows = byId('DefectRows');
    const urgencyFormat = new Intl.NumberFormat('es-CL', { minimumFractionDigits: 1, maximumFractionDigits: 16 });
    const isLiveAutoSave = () => Boolean(window.projectWorkspace?.active?.plan?.auto_save && !window.projectWorkspace?.active?.plan?.is_draft);
    let current = null, pendingAction = null, closingForAction = false;

    function resolveOpenExcel(context) {
        if (!context) return null;
        if (typeof context.options.getOpenExcel === 'function') {
            return context.options.getOpenExcel(context.button) || null;
        }
        return context.options.openExcel || null;
    }

    function status(message, error = false) {
        byId('Status').textContent = message;
        byId('Status').classList.toggle('text-danger', error);
        byId('Status').classList.toggle('mt-2', Boolean(message));
    }

    function isCurrent(context) { return context === current && appState.user?.id === context.user; }

    async function request(url, data) {
        const options = { credentials: 'same-origin', cache: 'no-store' };
        if (data) Object.assign(options, {
            method: 'POST', headers: { 'X-CSRFToken': csrfToken(), 'Content-Type': 'application/json' }, body: JSON.stringify(data),
        });
        const response = await fetch(url, options);
        const result = await response.json().catch(() => ({}));
        if (!response.ok) {
            if (response.status === 401) window.appAuth?.expire();
            throw new Error(result.error || 'No se pudo consultar la descripción del botón.');
        }
        return result;
    }

    function renderRows(context) {
        const container = byId('Rows');
        container.replaceChildren();
        if (!context.data) return;
        if (!context.editing) {
            const list = document.createElement('dl');
            list.className = 'button-details-list mb-0';
            for (const row of context.data.descriptions) {
                const entry = document.createElement('div');
                const key = document.createElement('dt'), value = document.createElement('dd');
                key.textContent = row.key;
                value.textContent = row.value.trim() ? row.value : 'Vacío';
                value.classList.toggle('text-muted', !row.value.trim());
                entry.append(key, value);
                list.append(entry);
            }
            if (list.childElementCount) container.append(list);
            else container.textContent = 'Este botón aún no tiene descripción.';
            return;
        }
        for (const [index, row] of context.draft.entries()) {
            const entry = document.createElement('div');
            entry.className = 'button-details-edit-row';
            const key = document.createElement('input');
            key.className = 'form-control form-control-sm'; key.maxLength = 100; key.value = row.key;
            key.placeholder = 'Clave'; key.setAttribute('aria-label', 'Clave ' + (index + 1));
            key.oninput = () => { row.key = key.value; };
            const value = document.createElement('textarea');
            value.className = 'form-control form-control-sm'; value.maxLength = 2000; value.value = row.value;
            value.rows = 1; value.placeholder = 'Valor'; value.setAttribute('aria-label', 'Valor ' + (index + 1));
            value.oninput = () => { row.value = value.value; };
            const remove = document.createElement('button');
            remove.type = 'button'; remove.className = 'btn btn-outline-danger btn-sm'; remove.textContent = 'Quitar';
            remove.setAttribute('aria-label', 'Quitar descripción ' + (index + 1));
            remove.onclick = () => { context.draft.splice(index, 1); render(context); if (isLiveAutoSave()) saveDetails(false); };
            entry.append(key, value, remove);
            container.append(entry);
        }
    }

    function addDefect(defect = {}) {
        const row = byId('DefectRow').content.firstElementChild.cloneNode(true);
        for (const field of ['key', 'value', 'urgency']) row.querySelector(`[name="${field}"]`).value = defect[field] ?? '';
        const recipient = row.querySelector('select');
        recipient.add(new Option('Ningún usuario adicional', ''));
        for (const { value, label } of current.data.defect_recipient_options) recipient.add(new Option(label, value));
        if (defect.recipient && ![...recipient.options].some(option => option.value === defect.recipient)) {
            recipient.add(new Option('Usuario no disponible', defect.recipient));
        }
        recipient.value = defect.recipient || '';
        const checkbox = row.querySelector('[name="assign_repair"]');
        row.dataset.repairId = defect.repair_id || '';
        checkbox.checked = Boolean(defect.repair_id);
        const locked = current.data.locked_repairs.includes(defect.repair_id);
        row.querySelector('[data-repair-control]').hidden = !current.data.can_assign_repair;
        row.querySelector('[data-repair-status]').hidden = !locked;
        function updateAssignment() {
            const eligible = current.data.defect_recipient_options.find(option => option.value === recipient.value)?.can_repair;
            checkbox.disabled = locked || !eligible;
            if (!locked && !eligible) checkbox.checked = false;
        }
        recipient.onchange = updateAssignment;
        updateAssignment();
        if (locked) {
            for (const field of row.querySelectorAll('input, textarea, select, button')) field.disabled = true;
        }
        row.querySelector('button').onclick = () => {
            row.remove();
            byId('AddDefect').focus();
        };
        defectRows.append(row);
        return row;
    }

    function readDefects() {
        return [...defectRows.children].map(row => {
            const [key, urgency, value, recipient] = row.querySelectorAll('input, textarea, select');
            if (!key.value.trim() || !value.value.trim()) throw new Error('Completa la pieza y su desperfecto.');
            if (!urgency.validity.valid) throw new Error('Indica una urgencia entre 1 y 10.');
            const result = { key: key.value.trim(), value: value.value.trim(), urgency: urgency.valueAsNumber, recipient: recipient.value };
            if (row.dataset.repairId) result.repair_id = row.dataset.repairId;
            const assigned = row.querySelector('[name="assign_repair"]').checked;
            if (assigned !== Boolean(result.repair_id)) result.assign_repair = assigned;
            return result;
        });
    }

    function renderDefectSummary(defects, editing) {
        const section = byId('DefectSummary');
        section.hidden = editing || !defects?.length;
        const list = section.querySelector('dl');
        list.replaceChildren();
        if (section.hidden) return;
        for (const { key, value, urgency } of defects) {
            const row = document.createElement('div');
            const piece = document.createElement('dt'), description = document.createElement('dd');
            const severity = document.createElement('strong');
            piece.textContent = key;
            severity.textContent = `Urgencia ${urgencyFormat.format(urgency)}/10`;
            description.append(severity, document.createElement('br'), value);
            row.append(piece, description);
            list.append(row);
        }
    }

    function render(context) {
        const { data, editing, saving, options } = context;
        const mode = context.mode || 'description';
        const titles = { name: 'Cambiar nombre', appearance: 'Apariencia del botón', description: 'Descripción del botón', maintenance: 'Mantención del botón' };
        byId('Title').textContent = editing ? titles[mode] : data ? data.name || options.defaultName || 'Botón' : options.name || 'Descripción del botón';
        byId('Category').textContent = context.button.category_name || '';
        byId('Appearance').hidden = !editing || mode === 'maintenance';
        byId('NameSection').hidden = mode !== 'name';
        byId('ColorSection').hidden = mode !== 'appearance';
        byId('DescriptionSection').hidden = mode !== 'description';
        byId('MaintenanceEditor').hidden = !editing || mode !== 'maintenance';
        byId('ClearMaintenance').hidden = !data?.maintenance || data.maintenance_required;
        byId('MaintenanceSummary').hidden = editing || !data?.maintenance;
        renderDefectSummary(data?.maintenance_defects, editing);
        const latest = data?.latest_maintenance;
        byId('MaintenanceResult').hidden = editing || !latest;
        if (latest) {
            byId('MaintenanceResultTitle').textContent = latest.title;
            byId('MaintenanceResultDescription').textContent = latest.description;
            byId('MaintenanceResultDate').dateTime = latest.performed_on;
            byId('MaintenanceResultDate').textContent = window.buttonMaintenanceForm.formatDate(latest.performed_on);
            const partsBox = byId('MaintenanceResultParts');
            if (partsBox) {
                const used = Array.isArray(latest.used_parts) ? latest.used_parts : [];
                partsBox.replaceChildren();
                if (used.length) {
                    const heading = document.createElement('strong');
                    heading.className = 'd-block mb-1';
                    heading.textContent = 'Repuestos utilizados';
                    const list = document.createElement('ul');
                    list.className = 'spare-usage-list mb-0';
                    for (const item of used) {
                        const li = document.createElement('li');
                        const code = item.code ? ` (${item.code})` : '';
                        li.textContent = `${item.name}${code} ×${item.quantity}`;
                        list.append(li);
                    }
                    partsBox.append(heading, list);
                    partsBox.hidden = false;
                } else {
                    partsBox.hidden = true;
                }
            }
        }
        const warning = byId('MaintenanceStatus');
        warning.textContent = data?.maintenance?.overdue ? 'Por favor realizar mantención'
            : data?.maintenance_required && !data.maintenance ? 'Registra la mantención obligatoria de este botón.' : '';
        warning.hidden = editing || !warning.textContent;
        byId('NextMaintenanceRow').hidden = !data?.maintenance?.next_date;
        if (data?.maintenance) {
            const { last_date, next_date } = data.maintenance;
            const { formatDate, frequency } = window.buttonMaintenanceForm;
            byId('LastMaintenance').textContent = formatDate(last_date);
            byId('MaintenanceFrequency').textContent = frequency(data.maintenance);
            byId('NextMaintenance').textContent = next_date ? formatDate(next_date) : '';
        }
        byId('Rows').hidden = editing ? mode !== 'description' : !data?.show_description;
        byId('Edit').hidden = !options.assign || !data?.can_edit || !data?.show_description || editing;
        byId('EditMaintenance').hidden = !options.assign || !data?.can_edit || editing;
        byId('Add').hidden = byId('Save').hidden = byId('Cancel').hidden = !editing;
        byId('Add').hidden = !editing || mode !== 'description';
        byId('Save').textContent = mode === 'description' ? 'Guardar descripción' : 'Guardar cambios';
        const hasExcel = Boolean(resolveOpenExcel(context));
        byId('Excel').hidden = editing;
        byId('Assign').hidden = !options.assign || !data?.can_edit || hasExcel || editing;
        renderRows(context);
        for (const id of controls) byId(id).disabled = saving;
        byId('Add').disabled = saving || (context.draft?.length || 0) >= 64;
        byId('Excel').disabled = saving || editing || !hasExcel;
        for (const control of byId('Appearance').querySelectorAll('input')) control.disabled = saving;
        byId('Maintenance').disabled = saving;
        byId('Assignment').disabled = saving;
        byId('Defects').disabled = saving;
        for (const control of byId('Rows').querySelectorAll('input,textarea,button')) control.disabled = saving;
        byId('Color').disabled = saving || !byId('CustomColor').checked;
    }

    async function open(button, options) {
        if (!button.details_url || !(await window.workbookEditor.requestClose())) return;
        pendingAction = null;
        closingForAction = false;
        const context = current = { button, options, user: appState.user?.id, data: null, editing: false, saving: false };
        const initialWorkbook = options.workbook || options.getWorkbook?.(button) || null;
        if (initialWorkbook) window.workbookEditor?.prefetch?.(initialWorkbook);
        status('Cargando datos del botón…');
        render(context);
        modal.show();
        try {
            const data = await request(button.details_url);
            if (!isCurrent(context)) return;
            context.data = data;
            const resolvedWorkbook = options.workbook || options.getWorkbook?.(data) || options.getWorkbook?.(button) || null;
            if (resolvedWorkbook) window.workbookEditor?.prefetch?.(resolvedWorkbook);
            render(context);
            status(resolveOpenExcel(context) ? '' : 'Este botón todavía no tiene una hoja vinculada.');
            if (options.edit && data.can_edit) startEdit(typeof options.edit === 'string' ? options.edit : 'description');
        } catch (error) { if (isCurrent(context)) status(error.message, true); }
    }

    function afterClose(action) {
        if (!action) return;
        if (closingForAction) {
            pendingAction = action;
            return;
        }
        pendingAction = action;
        closingForAction = true;
        if (!modal._isShown && !dialog.classList.contains('show') && !modal._isTransitioning) {
            pendingAction = null;
            closingForAction = false;
            action();
            return;
        }
        if (modal._isTransitioning) {
            if (!modal._isShown) return;
            let handled = false;
            const finishClose = () => {
                if (handled) return;
                handled = true;
                if (closingForAction) modal.hide();
            };
            dialog.addEventListener('shown.bs.modal', finishClose, { once: true });
            queueMicrotask(() => {
                if (!handled && closingForAction && !modal._isTransitioning && (modal._isShown || dialog.classList.contains('show'))) {
                    dialog.removeEventListener('shown.bs.modal', finishClose);
                    finishClose();
                }
            });
            return;
        }
        modal.hide();
    }

    byId('Excel').onclick = () => afterClose(resolveOpenExcel(current));
    byId('Assign').onclick = () => afterClose(current?.options.assign);
    function startEdit(mode) {
        if (!current?.options.assign || !current.data?.can_edit) return;
        current.editing = true;
        current.mode = mode;
        current.draft = current.data.descriptions.map(row => ({ ...row }));
        byId('Name').value = current.data.name;
        byId('Name').maxLength = current.options.kind === 'dxf' ? 255 : 120;
        byId('CustomColor').checked = Boolean(current.data.color);
        byId('Enabled').checked = current.data.show_description;
        byId('Color').value = current.data.color || defaultPlanButtonColor;
        if (mode === 'maintenance') {
            maintenanceForm.set(current.data.maintenance);
            maintenanceForm.setRequired(current.data.maintenance_required);
            assignmentForm.set(current.data.maintenance_assignment);
            defectRows.replaceChildren();
            for (const defect of current.data.maintenance_defects) addDefect(defect);
        }
        render(current);
        status('');
        const focus = { name: 'Name', appearance: 'CustomColor', description: 'Enabled', maintenance: 'MaintenanceDate' };
        byId(focus[mode]).focus();
    }
    byId('Edit').onclick = () => startEdit('description');
    byId('EditMaintenance').onclick = () => startEdit('maintenance');
    byId('ClearMaintenance').onclick = () => maintenanceForm.set(null);
    byId('AddDefect').onclick = () => addDefect().querySelector('input').focus();
    byId('CustomColor').onchange = () => { byId('Color').disabled = !byId('CustomColor').checked; };
    byId('Add').onclick = () => {
        if (!current?.editing || current.draft.length >= 64) return;
        current.draft.push({ key: '', value: '' });
        render(current);
        byId('Rows').lastElementChild?.querySelector('input')?.focus();
    };
    byId('Cancel').onclick = () => {
        if (!current) return;
        if (current.mode !== 'description') { modal.hide(); return; }
        current.editing = false; render(current); status('');
    };
    async function saveDetails(finish = true) {
        const context = current;
        if (!context?.editing) return;
        if (context.saving) {
            context.repeatSave = true;
            if (finish) context.pendingFinish = true;
            return;
        }
        const data = {};
        if (context.mode === 'name') data.name = byId('Name').value;
        if (context.mode === 'appearance') data.color = byId('CustomColor').checked ? byId('Color').value : '';
        if (context.mode === 'description') {
            data.show_description = byId('Enabled').checked;
            if (JSON.stringify(context.draft) !== JSON.stringify(context.data.descriptions)) data.descriptions = context.draft;
        }
        if (context.mode === 'maintenance') {
            try {
                data.maintenance = maintenanceForm.read();
                data.maintenance_assignment = assignmentForm.read();
                const defects = readDefects();
                if (JSON.stringify(defects) !== JSON.stringify(context.data.maintenance_defects)) data.maintenance_defects = defects;
            }
            catch (error) { status(error.message, true); return; }
        }
        context.saving = true;
        if (finish) render(context);
        status('Guardando…');
        try {
            const result = await request(context.button.details_url, data);
            if (!isCurrent(context)) return;
            context.data = result;
            if (!finish && context.mode === 'description' && Array.isArray(result.descriptions) && Array.isArray(context.draft)) {
                context.draft = context.draft.map((row, index) => {
                    const matched = result.descriptions[index];
                    return matched && matched.key === row.key ? { ...row, id: matched.id } : row;
                });
            }
            context.editing = !finish;
            context.options.onSaved(result.button);
            status('Cambios guardados.');
        } catch (error) { if (isCurrent(context)) status(error.message, true); }
        finally {
            context.saving = false;
            if (isCurrent(context)) {
                if (finish) render(context);
                if (context.repeatSave) {
                    const nextFinish = Boolean(context.pendingFinish);
                    context.repeatSave = false;
                    context.pendingFinish = false;
                    if (nextFinish || (context.mode !== 'maintenance' && isLiveAutoSave())) {
                        saveDetails(nextFinish);
                        return;
                    }
                }
                if (!context.editing && ['name', 'appearance'].includes(context.mode)) modal.hide();
            }
        }
    }
    async function refreshLive(plan, meta = {}) {
        const context = current;
        if (!context || context.editing || context.saving || !dialog.classList.contains('show')) return;
        const buttons = (context.options.kind === 'pdf' ? plan.markers : plan.motors) || [];
        let updated = buttons.find(item => item.id === context.button.id);
        if (!updated && meta.replaced && context.options.kind === 'pdf') {
            const matches = buttons.filter(item =>
                item.page === context.button.page
                && Math.abs(item.x - context.button.x) < 1e-4
                && Math.abs(item.y - context.button.y) < 1e-4
                && (item.sheet_name || '') === (context.button.sheet_name || ''));
            if (matches.length === 1) updated = matches[0];
        }
        if (!updated) { modal.hide(); return; }
        Object.assign(context.button, updated);
        render(context);
        try {
            const fresh = await request(context.button.details_url);
            if (!isCurrent(context) || context.editing || context.saving) return;
            context.data = fresh;
            render(context);
            if (resolveOpenExcel(context) && byId('Status').textContent === 'Este botón todavía no tiene una hoja vinculada.') status('');
            else if (!resolveOpenExcel(context)) status('Este botón todavía no tiene una hoja vinculada.');
        } catch (_) {}
    }
    byId('Save').onclick = () => saveDetails();
    dialog.addEventListener('change', () => {
        if (current?.editing && current.mode !== 'maintenance' && isLiveAutoSave()) saveDetails(false);
    });
    dialog.addEventListener('hide.bs.modal', event => { if (current?.saving) event.preventDefault(); });
    dialog.addEventListener('hidden.bs.modal', () => {
        const nextAction = closingForAction ? pendingAction : null;
        current = null;
        pendingAction = null;
        closingForAction = false;
        if (nextAction) Promise.resolve().then(() => nextAction());
    });
    window.buttonDetails = { open, refreshLive };
})();
