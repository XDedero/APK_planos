/* The Django API persists the drawing and each motor's Excel independently. */
(() => {
    const status = document.getElementById('planStatus');
    const viewerSection = document.getElementById('dxfViewerSection');
    const motorList = document.getElementById('motorList');
    const motorCard = document.getElementById('selectedMotorCard');
    const excelFileInput = document.getElementById('excelFileInput');
    excelFileInput.accept = window.workbookFields.buttonUploadAccept;
    let busy = false;
    let revision = 0;
    let pendingAssignment = null;
    const viewer = new DxfViewer(document.getElementById('dxfViewport'), id => {
        if (busy || viewer.moving) return;
        activateMotor(id);
    });
    const activeKey = () => `dxf.activePlan.${appState.user?.id || 'anonymous'}`;
    const permissions = () => ({...appState.user?.permissions, ...appState.currentPlan?.permissions});
    let placing = false;

    function remember(id) {
        try {
            if (id) localStorage.setItem(activeKey(), String(id));
            else localStorage.removeItem(activeKey());
        } catch (_) { /* Browser storage is optional; server storage remains available. */ }
    }

    function showError(message) {
        document.getElementById('errorNoPlanText').textContent = message;
        errorNoPlanAlert.style.display = 'flex';
        if (window.projectWorkspace?.full && window.projectWorkspace.active?.kind === 'dxf') window.projectWorkspace.reportError(message);
    }

    function setBusy(value, message = '') {
        busy = value;
        btnRemovePlan.disabled = value;
        if (message) status.textContent = message;
        updateActions();
        window.projectWorkspace?.update();
    }

    function waitForPlacementPaint() {
        return new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    }

    async function request(url, file, values) {
        if (location.protocol === 'file:') throw new Error('Abra la aplicación completa para acceder a sus archivos locales.');
        const options = { credentials: 'same-origin', cache: 'no-store' };
        if (file) {
            const token = document.cookie.split('; ').find((entry) => entry.startsWith('csrftoken='))?.slice(10);
            const body = new FormData();
            body.append('file', await window.workbookFields.normalizeButtonUpload(file));
            options.method = 'POST';
            options.body = body;
            options.headers = { 'X-CSRFToken': decodeURIComponent(token || '') };
        } else if (values !== undefined) {
            options.method = 'POST';
            options.body = JSON.stringify(values);
            options.headers = { 'Content-Type': 'application/json', 'X-CSRFToken': csrfToken() };
        }
        let response;
        try { response = await fetch(url, options); }
        catch (_) { throw new Error('No se pudo acceder a los datos de la aplicación. Intente nuevamente.'); }
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            if (response.status === 401) window.appAuth.expire();
            if (response.status === 403) await window.appAuth.refresh().catch(() => {});
            throw new Error(data.error || 'No se pudo completar la operación.');
        }
        return data;
    }

    function selectedMotor() {
        return appState.currentPlan?.motors.find((motor) => motor.id === appState.selectedMotorId);
    }

    function motorName(motor) {
        const custom = (motor?.name || '').trim();
        if (custom) return custom;
        const index = appState.currentPlan?.motors.findIndex((item) => item.id === motor?.id) ?? -1;
        return index >= 0 ? `Botón ${index + 1}` : 'Botón';
    }

    function updateMotorCard() {
        const motor = selectedMotor();
        motorCard.hidden = !motor;
        excelLinkedSection.style.display = motor?.excel ? 'block' : 'none';
        if (window.projectWorkspace?.active?.kind === 'dxf') window.projectWorkspace.selection(motor ? {
            buttonId: motor.id, name: motorName(motor), assign: motor.can_edit ? chooseExcel : null,
            remove: motor.can_edit ? deleteSelectedMarker : null,
            target: { category_id: motor.category_id, name: motorName(motor), assign_url: motor.assign_url, apply(result) {
                const current = appState.currentPlan?.motors.find((item) => item.id === result.motor.id);
                if (!current) return null;
                Object.assign(current, result.motor);
                appState.selectedMotorId = current.id;
                switchView(viewImportAutoCAD);
                updatePlanCardUI();
                viewer.select(current.id);
                window.projectWorkspace.dirty();
                return { ...current.excel, removeMarker: permissions().can_delete_cad_marker ? deleteSelectedMarker : null };
            } },
        } : null);
        if (!motor) return;
        document.getElementById('selectedMotorName').textContent = [motorName(motor), motor.category_name].filter(Boolean).join(' · ');
        const number = (value) => value.toLocaleString('es-CL', { maximumFractionDigits: 6 });
        document.getElementById('selectedMotorCoordinates').textContent = `X: ${number(motor.x)} · Y: ${number(motor.y)} · Z: ${number(motor.z)} (unidades del dibujo)`;
        document.getElementById('selectedMotorHint').textContent = motor.excel
            ? 'Hoja del Excel del plano. Puede vincularla también a otros botones.'
            : 'Elija una hoja, una ficha vacía o una pieza guardada.';
        if (motor.excel) {
            excelFileName.textContent = motor.sheet_name || motor.excel.name;
            document.getElementById('excelSheets').textContent = `Hojas: ${motor.excel.sheets.join(', ')}`;
        }
    }

    function selectMotor(id, center = false) {
        const motor = appState.currentPlan?.motors.find((item) => item.id === id);
        if (!motor) return;
        resetPreview();
        appState.selectedMotorId = id;
        viewer.select(id);
        if (center) viewer.focusMotor(id);
        for (const button of motorList.querySelectorAll('button')) button.setAttribute('aria-pressed', String(Number(button.dataset.motorId) === id));
        updateMotorCard();
        errorNoPlanAlert.style.display = 'none';
        status.textContent = `${motorName(motor)} seleccionado. Pulse de nuevo para abrir su ficha.`;
    }

    function activateMotor(id, center = false) {
        if (busy || viewer.moving) return;
        const motor = appState.currentPlan?.motors.find((item) => item.id === id);
        if (!motor) return;
        if (window.planExcel?.handlePickedMarker?.(motor)) return;
        const alreadySelected = appState.selectedMotorId === id;
        selectMotor(id, center);
        if (window.projectWorkspace?.absolute) {
            const motor = selectedMotor();
            if (motor?.excel) showPreview();
        } else if (alreadySelected) openSelectedButton();
    }

    function deselectMotor() {
        appState.selectedMotorId = null;
        viewer.select(null);
        for (const button of motorList.querySelectorAll('button')) button.setAttribute('aria-pressed', 'false');
        updateMotorCard();
        status.textContent = '';
    }

    function updatePlanCardUI() {
        const plan = appState.currentPlan;
        loadedPlanCard.style.display = plan ? 'block' : 'none';
        viewerSection.hidden = !plan;
        if (plan) {
            planFileName.textContent = plan.name;
            planFileSize.textContent = `${(plan.size / 1024).toLocaleString('es-CL', { maximumFractionDigits: 1 })} KB`;
            planFileDate.textContent = new Date(plan.date).toLocaleDateString('es-CL');
            document.getElementById('motorCount').textContent = `${plan.motors.length} motores`;
            document.getElementById('noMotorsMessage').hidden = plan.motors.length !== 0;
            document.getElementById('noMotorsMessage').textContent = `No se encontró la palabra ${plan.motor_keyword} en el plano. Puede añadir botones manualmente.`;
        }
        motorList.replaceChildren();
        for (const motor of plan?.motors || []) {
            const button = document.createElement('button');
            button.type = 'button';
            button.dataset.motorId = motor.id;
            button.setAttribute('aria-pressed', String(motor.id === appState.selectedMotorId));
            const dot = document.createElement('span');
            dot.className = 'plan-button-color-dot';
            dot.setAttribute('aria-hidden', 'true');
            dot.style.backgroundColor = motor.button_color || defaultPlanButtonColor;
            button.append(
                dot,
                document.createTextNode([motorName(motor), motor.category_name, motor.sheet_name || motor.source_sheet || 'Sin hoja asignada'].filter(Boolean).join(' · ')),
            );
            button.addEventListener('click', () => activateMotor(motor.id, true));
            motorList.append(button);
        }
        updateMotorCard();
        updateActions();
        activateProject();
    }

    async function openPlan(plan, currentRevision, { resumeDraft = false } = {}) {
        if (!resumeDraft) plan = await window.planVersions.beforeOpen(plan);
        if (!plan || currentRevision !== revision) return false;
        plan = await window.projectWorkspace.preparePlan(plan, { resumeDraft });
        const source = await window.relOffline?.planSource(plan).catch(() => null);
        const response = source || await fetch(plan.svg_url, { credentials: 'same-origin' });
        if (!source && !response.ok) throw new Error('No se pudo cargar la vista del plano. Puede volver a abrirlo desde Planos guardados.');
        const drawing = await response.text();
        if (currentRevision !== revision) return;
        resetPreview();
        const previous = appState.currentPlan;
        appState.currentPlan = plan;
        appState.selectedMotorId = null;
        updatePlanCardUI();
        try { viewer.load(drawing, plan.motors); }
        catch (error) {
            appState.currentPlan = previous;
            updatePlanCardUI();
            throw error;
        }
        remember(plan.original_plan_id || plan.id);
        setMode('explore');
        activateProject();
        status.textContent = plan.workbook_error || (plan.motors.length
            ? 'Pulse un motor para seleccionarlo y vuelva a pulsarlo para abrir su ficha.'
            : 'Plano listo. Puede desplazarse y ampliar el dibujo.');
        errorNoPlanAlert.style.display = 'none';
        return true;
    }

    function close() {
        window.planExcel?.clearMinimizedDraft?.();
        window.projectWorkspace?.deactivate('dxf');
        revision += 1;
        appState.currentPlan = null;
        appState.selectedMotorId = null;
        pendingAssignment = null;
        placing = viewer.placing = false;
        resetPreview();
        excelFileInput.value = '';
        remember(null);
        viewer.clear();
        setBusy(false);
        updatePlanCardUI();
        status.textContent = '';
    }

    function chooseExcel() {
        if (busy) return;
        if (!permissions().can_assign) { showError('Su usuario no tiene permiso para modificar el Excel de los motores.'); return; }
        if (!appState.currentPlan) { showError('Abra un plano guardado para asignar un Excel.'); return; }
        const motor = selectedMotor();
        if (!motor) { showError('Toque un motor en el plano o selecciónelo en la lista antes de asignar su Excel.'); return; }
        if (window.planExcel) { window.planExcel.assign('dxf', appState.currentPlan, motor); return; }
        pendingAssignment = { planId: appState.currentPlan.id, motorId: motor.id, url: motor.assign_url };
        excelFileInput.value = '';
        excelFileInput.click();
    }

    excelFileInput.addEventListener('change', async () => {
        const file = excelFileInput.files[0];
        const assignment = pendingAssignment;
        excelFileInput.value = '';
        pendingAssignment = null;
        if (!file || !assignment || busy || !permissions().can_assign) return;
        const currentRevision = revision;
        try {
            setBusy(true, 'Validando y guardando el Excel del motor…');
            const tracker = window.projectWorkspace?.trackAutoSaveUpload;
            const { motor } = tracker
                ? await tracker(appState.currentPlan, {
                    label: 'Subiendo Excel del botón a la nube…',
                    doneLabel: 'Excel del botón subido a la nube',
                    anchor: () => document.querySelector(`#dxfViewport [data-motor-id="${assignment.motorId}"] .motor-pin`)
                        || document.querySelector(`#dxfViewport [data-motor-id="${assignment.motorId}"]`)
                        || document.getElementById('btnAssignExcel'),
                }, () => request(assignment.url, file))
                : await request(assignment.url, file);
            if (currentRevision !== revision || appState.currentPlan?.id !== assignment.planId) return;
            const currentMotor = appState.currentPlan.motors.find((item) => item.id === assignment.motorId);
            Object.assign(currentMotor, motor);
            resetPreview();
            viewer.select(appState.selectedMotorId);
            updatePlanCardUI();
            status.textContent = `${motor.excel.name} guardado para ${motorName(motor)}.`;
            window.projectWorkspace?.dirty();
            errorNoPlanAlert.style.display = 'none';
        } catch (error) { if (currentRevision === revision) { showError(error.message); status.textContent = ''; } }
        finally { setBusy(false); }
    });

    btnRemovePlan.addEventListener('click', () => { if (!busy) close(); });
    document.getElementById('btnZoomIn').addEventListener('click', () => viewer.zoom(1.4));
    document.getElementById('btnZoomOut').addEventListener('click', () => viewer.zoom(1 / 1.4));
    document.getElementById('btnFitPlan').addEventListener('click', () => viewer.fit());

    async function listSaved() {
        return window.projectWorkspace?.listSaved();
    }

    async function restore() {
        let id;
        try { id = localStorage.getItem(activeKey()); } catch (_) { return; }
        if (!id || !/^\d+$/.test(id) || busy || appState.currentPlan) return;
        const currentRevision = ++revision;
        setBusy(true);
        try { await openPlan(await request(`/api/plans/${id}/`), currentRevision); }
        catch (_) { remember(null); }
        finally { setBusy(false); }
    }

    function resetPreview() {}

    function motorWorkbook(motor, targetPlan = appState.currentPlan) {
        if (!motor) return null;
        if (motor.excel) return motor.excel;
        const sheet = motor.sheet_name || motor.source_sheet;
        const base = targetPlan?.workbook;
        if (!sheet || !base?.id) return null;
        const metadataBase = (base.metadata_url || `/api/pdf/workbooks/${base.id}/metadata/`).split('?')[0];
        return {
            ...base,
            preferred_sheet: sheet,
            context: 'motor',
            metadata_url: `${metadataBase}?${new URLSearchParams({ sheet, context: 'motor' })}`,
        };
    }

    async function openSelectedButton() {
        const motor = selectedMotor();
        const excel = motorWorkbook(motor);
        if (motor?.show_description || motor?.maintenance || motor?.maintenance_required || motor?.has_maintenance_defects ||
            motor?.has_unscheduled_maintenance_result) await showButtonDetails();
        else if (excel) await showPreview();
        else if (motor?.can_edit && !busy && permissions().can_assign) chooseExcel();
    }

    async function showButtonDetails(edit = false) {
        const motor = selectedMotor(), plan = appState.currentPlan;
        if (!motor) return;
        const initialExcel = motorWorkbook(motor, plan);
        await window.buttonDetails.open(motor, {
            kind: 'dxf', name: motorName(motor), edit, defaultName: `Botón ${plan.motors.indexOf(motor) + 1}`,
            openExcel: initialExcel ? showPreview : null,
            getOpenExcel: (button) => (motorWorkbook(button, plan) ? showPreview : null),
            assign: motor.can_edit && permissions().can_assign ? chooseExcel : null,
            onSaved(updated) {
                if (appState.currentPlan !== plan) return;
                Object.assign(motor, updated);
                viewer.updateButtonAppearance(motor);
                updatePlanCardUI();
                window.projectWorkspace?.dirty();
            },
        });
    }

    async function showPreview() {
        const motor = selectedMotor();
        const excel = motorWorkbook(motor);
        if (!excel || !permissions().can_view) return;
        await window.workbookEditor.open({ ...excel, removeMarker: permissions().can_delete_cad_marker ? deleteSelectedMarker : null });
    }

    function updateActions() {
        const plan = appState.currentPlan;
        document.getElementById('btnRenameCadPlan').hidden = !plan || !permissions().can_change_plan;
        document.getElementById('btnDeleteCadPlan').hidden = !plan || !permissions().can_delete_plan;
        document.getElementById('btnAddCadMarker').hidden = !permissions().can_assign;
        document.getElementById('btnAddCadMarker').disabled = busy || !permissions().can_assign;
        document.getElementById('btnMoveCadMarker').hidden = !permissions().can_change_plan;
    }

    let placementOptions = null;
    viewer.onPlace = async (svg_x, svg_y) => {
        const plan = appState.currentPlan;
        if (!plan || busy || !placing) return;
        const currentRevision = revision;
        const options = placementOptions;
        const source = options?.origin === 'copy' ? plan.motors.find(item => item.id === options.copy_button_id) : null;
        const isCurrent = () => currentRevision === revision && appState.currentPlan === plan;
        const number = plan.motors.length + 1;
        const position = { svg_x, svg_y };
        const placementError = window.planSectors?.placementError(options?.sector_id, position);
        if (placementError) {
            status.textContent = placementError;
            if (window.projectWorkspace?.full) window.projectWorkspace.reportStatus(placementError, true);
            return;
        }
        if (options?.reassignButtonId) {
            if (await moveMotor(options.reassignButtonId, {svg_x, svg_y, sector_id: options.sector_id})) setMode('explore');
            return;
        }
        if (!permissions().can_assign) return;
        let openPiece = false;
        setMode('explore');
        errorNoPlanAlert.style.display = 'none';
        const named = Boolean((source ? source.name : options?.name || options?.label || '').trim());
        viewer.setPendingMarker({x: svg_x, y: svg_y, number, named,
            color: source?.button_color || options?.button_color || defaultPlanButtonColor, scale: source?.button_scale ?? 1});
        status.textContent = 'Confirmando el botón…';
        if (window.projectWorkspace?.full) window.projectWorkspace.reportStatus('Confirmando el botón…');
        const setAddButtonLoading = (active) => {
            for (const button of [document.getElementById('btnAddCadMarker'), document.getElementById('fullscreenAddMarker')]) {
                if (!button) continue;
                button.classList.toggle('is-loading-button', active);
                if (active) button.setAttribute('aria-busy', 'true');
                else button.removeAttribute('aria-busy');
            }
        };
        try {
            await waitForPlacementPaint();
            if (!isCurrent()) return;
            setBusy(true);
            setAddButtonLoading(true);
            const runCreate = () => (options
                ? window.planExcel.createButton(plan.markers_url, position, options)
                : request(plan.markers_url, null, position));
            const tracker = window.projectWorkspace?.trackAutoSaveUpload;
            const hasExcelUpload = Boolean(options?.file || options?.staged_file_id);
            const { motor } = tracker
                ? await tracker(plan, {
                    label: hasExcelUpload ? 'Subiendo botón con Excel a la nube…' : 'Subiendo botón a la nube…',
                    doneLabel: hasExcelUpload ? 'Botón con Excel subido a la nube' : 'Botón subido a la nube',
                    anchor: (created) => {
                        const id = created?.motor?.id;
                        return (id && (document.querySelector(`#dxfViewport [data-motor-id="${id}"] .motor-pin`)
                            || document.querySelector(`#dxfViewport [data-motor-id="${id}"]`)))
                            || document.querySelector('#dxfViewport .plan-pin-pending .motor-pin')
                            || document.querySelector('#dxfViewport .plan-pin-pending')
                            || (window.projectWorkspace?.full ? document.getElementById('fullscreenAddMarker') : document.getElementById('btnAddCadMarker'));
                    },
                }, runCreate)
                : await runCreate();
            if (!isCurrent()) return;
            if (!motor?.id) throw new Error('No se recibió la confirmación del botón.');
            viewer.setPendingMarker(null);
            plan.motors.push(motor);
            viewer.addMotor(motor);
            viewer.updatePins();
            updatePlanCardUI();
            selectMotor(motor.id);
            status.textContent = 'Botón creado y seleccionado. Pulse de nuevo para abrir su ficha.';
            if (window.projectWorkspace?.full) window.projectWorkspace.reportStatus('Botón creado y seleccionado.');
            window.projectWorkspace?.dirty();
            openPiece = options?.origin === 'piece';
        } catch (error) {
            if (isCurrent()) {
                status.textContent = 'No se pudo confirmar la creación del botón.';
                showError(error.message);
            }
        } finally {
            setAddButtonLoading(false);
            if (isCurrent()) {
                viewer.setPendingMarker(null);
                setBusy(false);
            }
        }
        if (openPiece && isCurrent() && viewImportAutoCAD.classList.contains('active')) await showPreview();
    };
    async function setMode(mode, placement = null) {
        if (mode === 'move' && !permissions().can_change_plan) return;
        if (mode === 'add' && !(placement?.reassignButtonId ? permissions().can_change_plan : permissions().can_assign)) return;
        if (mode === 'add' && window.planExcel) {
            const current = appState.currentPlan;
            const options = placement || await window.planExcel.newButtonOptions();
            if (!options || current !== appState.currentPlan) return;
            placementOptions = options;
        } else {
            placementOptions = null;
        }
        placing = viewer.placing = mode === 'add';
        viewer.moving = mode === 'move';
        viewer.container.classList.toggle('placing-marker', viewer.placing);
        viewer.container.classList.toggle('moving-markers', viewer.moving);
        document.getElementById('btnAddCadMarker').setAttribute('aria-pressed', String(placing));
        document.getElementById('btnMoveCadMarker').setAttribute('aria-pressed', String(viewer.moving));
        window.projectWorkspace?.modeChanged(mode, placement?.origin === 'copy');
        status.textContent = placing ? (placement?.origin === 'copy' ? 'Elige dónde colocar la copia del botón.' : 'Toque el plano donde desea añadir el botón.') : viewer.moving ? 'Arrastre un botón hasta su nueva ubicación. Pulse dos veces fuera para salir del modo mover.' : 'Puede recorrer el plano.';
        const sector = appState.currentPlan?.sectors?.find(item => item.id === placementOptions?.sector_id);
        if (placing && sector) {
            status.textContent = placement?.reassignButtonId ? `Reubica el botón dentro del sector «${sector.name}».`
                : `Coloca el botón dentro del sector «${sector.name}».`;
            if (window.projectWorkspace?.full) window.projectWorkspace.reportStatus(status.textContent);
        }
    }
    document.getElementById('btnAddCadMarker').addEventListener('click', () => setMode(placing ? 'explore' : 'add'));
    document.getElementById('btnMoveCadMarker').addEventListener('click', () => setMode(viewer.moving ? 'explore' : 'move'));
    viewer.onMove = moveMotor;
    async function moveMotor(id, position) {
        const motor = appState.currentPlan?.motors.find((item) => item.id === id);
        if (!motor?.can_edit || busy || !permissions().can_change_plan) return false;
        const currentRevision = revision;
        setBusy(true);
        try {
            const { motor: moved } = await request(motor.move_url, null, position);
            if (currentRevision !== revision) return;
            Object.assign(motor, moved);
            const pin = viewer.pins.get(id);
            if (pin) {
                for (const circle of [pin.circle, pin.hit]) {
                    circle.setAttribute('cx', motor.svg_x);
                    circle.setAttribute('cy', motor.svg_y);
                }
                const bounds = pin.group.querySelector('.motor-bounds');
                for (const [index, name] of ['x', 'y', 'width', 'height'].entries()) bounds.setAttribute(name, motor.svg_bounds[index]);
            }
            viewer.update();
            selectMotor(id);
            window.projectWorkspace?.dirty();
            if ('sector_id' in position) window.projectWorkspace?.reportStatus('Sector del botón actualizado.');
            return true;
        } catch (error) { showError(error.message); }
        finally { setBusy(false); }
    }
    function refreshLive() {
        if (!appState.currentPlan) return;
        if (appState.selectedMotorId && !appState.currentPlan.motors.some(motor => motor.id === appState.selectedMotorId)) {
            appState.selectedMotorId = null;
        }
        for (const pin of viewer.pins.values()) pin.group.remove();
        viewer.pins.clear();
        for (const motor of appState.currentPlan.motors) viewer.addMotor(motor);
        viewer.select(appState.selectedMotorId);
        viewer.update();
        updatePlanCardUI();
        updateActions();
        updateMotorCard();
    }
    function activateProject() {
        if (appState.currentPlan && viewImportAutoCAD.classList.contains('active')) {
            window.projectWorkspace?.activate({ kind: 'dxf', plan: appState.currentPlan, viewport: viewer.container,
                viewer, setMode, moveButton: moveMotor, refresh: refreshLive, isBusy: () => busy });
            updateMotorCard();
        }
    }
    document.getElementById('btnRenameCadPlan').addEventListener('click', async () => {
        const plan = appState.currentPlan;
        if (!plan || busy) return;
        const name = window.prompt('Nombre del plano guardado', plan.name);
        if (name === null || name === plan.name) return;
        setBusy(true);
        try {
            const data = await request(plan.update_url, null, { name });
            plan.name = data.name;
            updatePlanCardUI();
            window.projectWorkspace?.dirty();
        } catch (error) { showError(error.message); }
        finally { setBusy(false); }
    });
    async function deleteSelectedMarker() {
        const plan = appState.currentPlan;
        const motor = selectedMotor();
        if (!plan || !motor?.can_edit || busy || !permissions().can_delete_cad_marker) return;
        if (!(await window.confirmAppAction('Eliminar botón', `¿Eliminar el botón «${motorName(motor)}» del plano?`, 'Eliminar botón', { danger: true }))) return;
        if (appState.currentPlan !== plan || selectedMotor() !== motor || busy || !(await window.workbookEditor.requestClose())) return;
        if (appState.currentPlan !== plan || selectedMotor() !== motor) return;
        const currentRevision = revision;
        setBusy(true);
        try {
            await request(motor.delete_url, null, {});
            if (currentRevision !== revision || appState.currentPlan !== plan) return;
            plan.motors = plan.motors.filter((item) => item.id !== motor.id);
            viewer.pins.get(motor.id)?.group.remove();
            viewer.pins.delete(motor.id);
            [...viewer.pins.values()].forEach((pin) => viewer.updateButtonAppearance(pin.motor));
            appState.selectedMotorId = null;
            setMode('explore');
            updatePlanCardUI();
            viewer.update();
            window.projectWorkspace.dirty();
            status.textContent = 'Botón eliminado.';
        }
        catch (error) { showError(error.message); }
        finally { setBusy(false); }
    }
    window.addEventListener('workbook-saved', (event) => {
        for (const motor of appState.currentPlan?.motors || []) {
            if (motor.excel?.id === event.detail.id) {
                const book = event.detail;
                const metadataUrl = motor.excel.metadata_url;
                const sourceUrl = motor.excel.select_source_url;
                Object.assign(motor.excel, book, { preferred_sheet: motor.source_sheet || motor.sheet_name,
                    metadata_url: metadataUrl, url: book.download_url, select_source_url: sourceUrl,
                    context: sourceUrl ? 'button-source' : 'motor' });
            }
        }
        updateMotorCard();
    });

    function permissionsChanged() {
        updateActions();
        if (!permissions().can_view && appState.currentPlan) {
            close();
            if (appState.user) switchView(viewMainMenu);
        }
        setBusy(busy);
        updateMotorCard();
    }

    window.planWorkflow = { close, listSaved, restore, permissionsChanged, activate: activateProject,
        swapPlan(nextPlan) {
            if (!nextPlan) return;
            appState.currentPlan = nextPlan;
            if (!nextPlan.motors.some(motor => motor.id === appState.selectedMotorId)) appState.selectedMotorId = null;
            setMode('explore');
            refreshLive();
            activateProject();
            remember(nextPlan.id);
        },
        get currentPlan() { return appState.currentPlan; },
        select: selectMotor,
        deselect: deselectMotor,
        editButtonDetails(mode = 'description') { return showButtonDetails(mode); },
        removeDeleted(id) {
            let remembered;
            try { remembered = localStorage.getItem(activeKey()); } catch (_) {}
            if (appState.currentPlan?.id === id || appState.currentPlan?.original_plan_id === id) {
                const documentId = window.workbookEditor?.metadata?.id;
                const current = appState.currentPlan;
                if (documentId && (current.workbook?.id === documentId || current.listing?.id === documentId || current.motors.some(motor => motor.excel?.id === documentId))) window.workbookEditor.close(true);
                close();
            } else if (remembered === String(id)) remember(null);
        },
        async open(plan, options) {
            switchView(viewImportAutoCAD);
            const currentRevision = ++revision;
            setBusy(true);
            try { return await openPlan(plan, currentRevision, options); }
            finally { if (currentRevision === revision) setBusy(false); }
        },
    };
    window.updatePlanCardUI = updatePlanCardUI;
})();
