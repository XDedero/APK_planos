/* Configurable PDF plans and the shared, editable workbook library. */
(() => {
    const byId = (id) => document.getElementById(id);
    const view = byId('viewImportPDF');
    const viewport = byId('pdfViewport');
    const dialog = byId('pdfMarkerDialog');
    const markerList = byId('pdfMarkerList');
    const markerSearch = byId('pdfMarkerSearch');
    const markerCategoryFilter = byId('pdfMarkerCategoryFilter');
    const library = byId('pdfWorkbookLibrary');
    let markerSearchQuery = '', markerCategoryId = '', lastCategoryOptionsSignature = '';
    let plan = null;
    const getPermissions = () => ({...appState.user?.permissions, ...plan?.permissions});
    let selectedId = null;
    let dialogMarkerId = null;
    let page = 1;
    let busy = false;
    let revision = 0;
    let mode = 'explore';
    let placementOptions = null;
    let focusBeforeDialog = null;
    let localMarkerSeq = 0;
    const nextLocalMarkerId = () => -(Date.now() * 1000 + (++localMarkerSeq % 1000));

    async function request(url, options = {}) {
        const method = options.method || 'GET';
        const headers = new Headers(options.headers || {});
        if (!['GET', 'HEAD', 'OPTIONS'].includes(method.toUpperCase())) headers.set('X-CSRFToken', csrfToken());
        let response;
        try {
            response = await fetch(url, { ...options, credentials: 'same-origin', cache: 'no-store', headers });
        } catch (cause) {
            const error = new Error('No se pudo acceder a los datos de la aplicación. Intente nuevamente.', { cause });
            error.isNetworkError = true;
            throw error;
        }
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            if (response.status === 401) window.appAuth?.expire();
            const error = new Error(data.error || 'No se pudo completar la operación.');
            error.status = response.status;
            error.data = data;
            throw error;
        }
        return data;
    }

    const post = (url, data) => request(url, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
    });
    const upload = async (url, file) => {
        const body = new FormData();
        body.append('file', file);
        return request(url, { method: 'POST', body });
    };
    const editor = window.workbookEditor = new WorkbookEditor({
        request,
        onSaved(workbook) {
            window.dispatchEvent(new CustomEvent('workbook-saved', { detail: workbook }));
            if (!plan) return;
            if (plan.workbook?.id === workbook.id) plan.workbook.revision = workbook.revision;
            if (plan.listing?.id === workbook.id) plan.listing.revision = workbook.revision;
            for (const marker of plan.markers) {
                if (marker.workbook?.id === workbook.id) {
                    const previous = marker.workbook;
                    marker.workbook = { ...workbook, preferred_sheet: marker.source_sheet || marker.sheet_name,
                        metadata_url: previous.metadata_url, select_source_url: previous.select_source_url, context: previous.context || 'motor' };
                }
            }
            updateMarkers();
        },
    });
    const viewer = new PdfPlanViewer(viewport, {
        pdfjsUrl: viewport.dataset.pdfjsUrl, workerUrl: viewport.dataset.workerUrl,
        onPlace: placeMarker,
        onSelect: (id) => selectMarker(id),
        onMove: moveMarker,
        onPageChange(detail) {
            if (page !== detail.page) closeAreaControls();
            page = detail.page;
            renderMarkerList();
            window.projectWorkspace?.update();
        },
        onError: showError,
    });

    function status(message) { byId('pdfStatus').textContent = message; }
    function showError(error) {
        byId('pdfError').textContent = error?.message || String(error);
        byId('pdfError').hidden = false;
        if (window.projectWorkspace?.full && window.projectWorkspace.active?.kind === 'pdf') window.projectWorkspace.reportError(error?.message || String(error));
    }
    function clearError() { byId('pdfError').hidden = true; }
    function setBusy(value) {
        busy = value;
        areaToggle.disabled = value;
        for (const id of ['btnImportPdf', 'btnPdfClosePlan', 'btnPdfAddMarker', 'btnPdfMoveMarker']) byId(id).disabled = value;
        for (const control of areaPanel.querySelectorAll('button,input')) control.disabled = value;
        for (const button of dialog.querySelectorAll('button')) button.disabled = value;
        updatePermissions();
        window.projectWorkspace?.update();
    }
    function waitForPlacementPaint() {
        return new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    }
    function selectedMarker() { return plan?.markers.find((marker) => marker.id === selectedId); }
    function markerName(marker) {
        return (marker.label || '').trim() || `Botón ${plan?.markers.findIndex((item) => item.id === marker.id) + 1}`;
    }
    async function setMode(next, placement = null) {
        if (next === 'add' && !(placement?.reassignButtonId ? getPermissions().can_change_pdf_plan : getPermissions().can_assign)) return;
        let sector;
        if (next === 'add' && window.planExcel) {
            const current = plan;
            const options = placement || await window.planExcel.newButtonOptions();
            if (!options || current !== plan) return;
            sector = current.sectors?.find(item => item.id === options.sector_id);
            if (sector && viewer.pageNumber !== sector.page) {
                try { await viewer.setPage(sector.page); }
                catch (error) { showError(error); return; }
                if (current !== plan) return;
            }
            placementOptions = options;
        } else {
            placementOptions = null;
        }
        window.projectWorkspace?.modeChanged(next, placement?.origin === 'copy');
        mode = next;
        viewer.setPlacing(next === 'add');
        viewer.setMoving(next === 'move');
        for (const [id, value] of [['btnPdfAddMarker', 'add'], ['btnPdfMoveMarker', 'move']]) {
            byId(id).classList.toggle('active', value === next);
            byId(id).setAttribute('aria-pressed', String(value === next));
        }
        byId('pdfModeHint').textContent = next === 'add'
            ? (placement?.origin === 'copy' ? 'Elige dónde colocar la copia del botón.' : 'Toque el punto del plano donde desea colocar el botón.')
            : next === 'move' ? 'Arrastre un botón hasta su nueva posición. Pulse dos veces fuera para salir del modo mover.'
            : 'Pulse un botón para seleccionarlo y vuelva a pulsarlo para abrir su ficha.';
        if (sector) {
            const message = placement?.reassignButtonId ? `Reubica el botón dentro del sector «${sector.name}».`
                : `Coloca el botón dentro del sector «${sector.name}».`;
            byId('pdfModeHint').textContent = message;
            if (window.projectWorkspace?.full) window.projectWorkspace.reportStatus(message);
        } else if (next === 'add' && window.projectWorkspace?.full) {
            window.projectWorkspace.reportStatus(byId('pdfModeHint').textContent);
        }
    }

    function colorDot(color) {
        const dot = document.createElement('span');
        dot.className = 'plan-button-color-dot';
        dot.setAttribute('aria-hidden', 'true');
        dot.style.backgroundColor = color || defaultPlanButtonColor;
        return dot;
    }

    function normalizeSearchText(value) {
        return String(value || '').trim().normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
    }

    function parseNumericLabel(label) {
        const trimmed = String(label || '').trim();
        if (!/^\d+(?:[.,]\d+)?$/.test(trimmed)) return null;
        const parsed = Number(trimmed.replace(',', '.'));
        return Number.isFinite(parsed) ? parsed : null;
    }

    function compareMarkers(a, b) {
        const rawA = (a.label || '').trim();
        const rawB = (b.label || '').trim();
        const numA = parseNumericLabel(rawA);
        const numB = parseNumericLabel(rawB);
        const groupA = numA !== null ? 0 : rawA !== '' ? 1 : 2;
        const groupB = numB !== null ? 0 : rawB !== '' ? 1 : 2;
        if (groupA !== groupB) return groupA - groupB;
        if (groupA === 0) {
            return (numA - numB)
                || rawA.localeCompare(rawB, 'es', { numeric: true, sensitivity: 'base' })
                || ((a.id || 0) - (b.id || 0));
        }
        if (groupA === 1) {
            return rawA.localeCompare(rawB, 'es', { numeric: true, sensitivity: 'base' })
                || ((a.id || 0) - (b.id || 0));
        }
        return (a.id || 0) - (b.id || 0);
    }

    function syncCategoryFilterOptions() {
        if (!markerCategoryFilter) return;
        const categories = new Map();
        for (const item of plan?.button_categories || []) {
            if (item?.id != null && (item.name || '').trim()) {
                categories.set(String(item.id), item.name.trim());
            }
        }
        let hasUncategorized = false;
        for (const marker of plan?.markers || []) {
            const name = (marker.category_name || '').trim();
            if (marker.category_id != null && String(marker.category_id)) {
                const key = String(marker.category_id);
                if (!categories.has(key) && name) categories.set(key, name);
            } else if (name) {
                const key = `name:${normalizeSearchText(name)}`;
                if (!categories.has(key)) categories.set(key, name);
            } else {
                hasUncategorized = true;
            }
        }
        const options = [...categories.entries()]
            .map(([value, label]) => ({ value, label }))
            .sort((a, b) => a.label.localeCompare(b.label, 'es', { numeric: true, sensitivity: 'base' }));
        if (hasUncategorized) options.push({ value: '__none__', label: 'Sin categoría' });
        const signature = JSON.stringify(options);
        if (signature !== lastCategoryOptionsSignature) {
            lastCategoryOptionsSignature = signature;
            markerCategoryFilter.replaceChildren(
                new Option('Todas las categorías', ''),
                ...options.map((item) => new Option(item.label, item.value)),
            );
        }
        if (markerCategoryId && !options.some((item) => item.value === markerCategoryId)) {
            markerCategoryId = '';
        }
        markerCategoryFilter.value = markerCategoryId;
    }

    function markerMatchesCategory(marker, selectedValue) {
        if (!selectedValue) return true;
        const name = (marker.category_name || '').trim();
        if (selectedValue === '__none__') return marker.category_id == null && !name;
        if (selectedValue.startsWith('name:')) return `name:${normalizeSearchText(name)}` === selectedValue;
        return marker.category_id != null && String(marker.category_id) === selectedValue;
    }

    function resetMarkerFilters() {
        markerSearchQuery = '';
        markerCategoryId = '';
        lastCategoryOptionsSignature = '';
        if (markerSearch) markerSearch.value = '';
        if (markerCategoryFilter) {
            markerCategoryFilter.replaceChildren(new Option('Todas las categorías', ''));
            markerCategoryFilter.value = '';
        }
    }

    function renderMarkerList() {
        syncCategoryFilterOptions();
        markerList.replaceChildren();
        const pageMarkers = (plan?.markers || []).filter((item) => item.page === page);
        const query = normalizeSearchText(markerSearchQuery);
        const visibleMarkers = pageMarkers
            .filter((marker) => markerMatchesCategory(marker, markerCategoryId)
                && (!query || normalizeSearchText(markerName(marker)).includes(query)))
            .sort(compareMarkers);
        for (const marker of visibleMarkers) {
            const button = document.createElement('button');
            button.type = 'button';
            button.dataset.markerId = marker.id;
            const body = document.createElement('span');
            body.className = 'pdf-marker-item-body';
            const nameSpan = document.createElement('span');
            nameSpan.className = 'pdf-marker-item-name';
            nameSpan.textContent = markerName(marker);
            body.append(nameSpan);
            const categoryName = (marker.category_name || '').trim();
            if (categoryName) {
                const categorySpan = document.createElement('span');
                categorySpan.className = 'pdf-marker-item-category';
                categorySpan.textContent = categoryName;
                body.append(categorySpan);
            }
            button.append(colorDot(marker.button_color), body);
            button.setAttribute('aria-pressed', String(marker.id === selectedId));
            button.addEventListener('click', () => selectMarker(marker.id));
            markerList.append(button);
        }
        if (plan && !pageMarkers.length) {
            const empty = document.createElement('p');
            empty.className = 'small text-muted mb-0';
            empty.textContent = 'Esta página todavía no tiene botones. Pulse «Añadir botón» para colocar el primero.';
            markerList.append(empty);
        } else if (plan && !markerList.childElementCount) {
            const empty = document.createElement('p');
            empty.className = 'small text-muted mb-0';
            empty.textContent = 'No se encontraron botones con ese filtro.';
            markerList.append(empty);
        }
    }

    function updateSelection() {
        const marker = selectedMarker();
        if (areaMarkerId !== marker?.id) closeAreaControls();
        const canEdit = marker?.can_edit === true && getPermissions().can_assign;
        const canAdjust = canEdit && marker.page === page;
        areaToggle.hidden = !canAdjust;
        areaToggle.disabled = busy;
        byId('pdfSelectedMarker').hidden = !marker;
        if (window.projectWorkspace?.active?.kind === 'pdf') window.projectWorkspace.selection(marker ? {
            buttonId: marker.id, name: markerName(marker), adjustArea: canAdjust ? openAreaControls : null,
            assign: canEdit ? configureMarker : null, remove: canEdit ? deleteSelectedMarker : null,
            target: { category_id: marker.category_id, name: markerName(marker), assign_url: marker.assign_url, apply(result) {
                const index = plan.markers.findIndex((item) => item.id === result.marker.id);
                if (index < 0) return null;
                plan.markers[index] = result.marker;
                selectedId = result.marker.id;
                switchView(view);
                activateProject();
                updateMarkers();
                window.projectWorkspace.dirty();
                return { ...result.marker.workbook, removeMarker: getPermissions().can_delete_pdf_marker ? deleteSelectedMarker : null };
            } },
        } : null);
        if (!marker) return;
        byId('pdfSelectedMarkerName').textContent = markerName(marker);
        byId('pdfSelectedWorkbookName').textContent = marker.sheet_name || marker.source_sheet || 'Elija una hoja del Excel del plano.';
    }

    function updateMarkers() {
        viewer.setMarkers(plan?.markers || []);
        viewer.select(selectedId);
        renderMarkerList();
        updateSelection();
    }

    function markerWorkbook(marker, targetPlan = plan) {
        if (!marker) return null;
        if (marker.workbook) return marker.workbook;
        const sheet = marker.sheet_name || marker.source_sheet;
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

    async function selectMarker(id, open = true) {
        if (busy || !plan || !appState.user) return;
        const marker = plan.markers.find((item) => item.id === Number(id));
        if (!marker) return;
        if (window.planExcel?.handlePickedMarker?.(marker)) return;
        const alreadySelected = selectedId === marker.id;
        selectedId = marker.id;
        updateMarkers();
        if (!open || (!alreadySelected && !window.projectWorkspace?.absolute) || mode === 'move') return;
        const workbook = markerWorkbook(marker);
        if (window.projectWorkspace?.absolute) {
            if (workbook) await openWorkbook(workbook);
            return;
        }
        await openSelectedButton(marker);
    }

    function deselectMarker() {
        selectedId = null;
        updateMarkers();
    }

    async function openSelectedButton(marker) {
        const workbook = markerWorkbook(marker);
        if (marker.show_description || marker.maintenance || marker.maintenance_required || marker.has_maintenance_defects ||
            marker.has_unscheduled_maintenance_result) await showButtonDetails(marker);
        else if (workbook) await openWorkbook(workbook);
        else await configureMarker();
    }

    async function showButtonDetails(marker, edit = false) {
        closeAreaControls();
        const currentPlan = plan;
        const initialWorkbook = markerWorkbook(marker, currentPlan);
        await window.buttonDetails.open(marker, {
            kind: 'pdf', name: markerName(marker), edit,
            defaultName: `Botón ${plan.markers.findIndex(item => item.id === marker.id) + 1}`,
            workbook: initialWorkbook,
            getWorkbook: (button) => markerWorkbook(button, currentPlan),
            openExcel: initialWorkbook ? () => openWorkbook(initialWorkbook) : null,
            getOpenExcel: (button) => {
                const resolved = markerWorkbook(button, currentPlan);
                return resolved ? () => openWorkbook(resolved) : null;
            },
            assign: marker.can_edit && getPermissions().can_assign ? configureMarker : null,
            onSaved(updated) {
                if (plan !== currentPlan) return;
                Object.assign(marker, updated);
                updateMarkers();
                window.projectWorkspace?.dirty();
            },
        });
    }

    async function openWorkbook(workbook) {
        closeAreaControls();
        hideDialog();
        try { await editor.open({ ...workbook, removeMarker: selectedMarker()?.can_edit && getPermissions().can_delete_pdf_marker ? deleteSelectedMarker : null }); }
        catch (error) { showError(error); }
    }

    async function configureMarker() {
        closeAreaControls();
        const marker = selectedMarker();
        if (!marker?.can_edit || !getPermissions().can_assign) return;
        if (window.planExcel) { await window.planExcel.assign('pdf', plan, marker); return; }
        focusBeforeDialog = document.activeElement;
        dialogMarkerId = marker.id;
        byId('pdfMarkerLabel').value = marker.label;

        const workbook = markerWorkbook(marker);
        byId('pdfMarkerCurrentWorkbook').textContent = workbook ? `Excel actual: ${workbook.name}` : 'Este botón todavía no tiene un Excel.';
        byId('btnPdfUnlinkWorkbook').hidden = !workbook;
        updatePermissions();
        byId('pdfMarkerDialogStatus').textContent = '';
        library.replaceChildren(new Option('Cargando biblioteca…', ''));
        dialog.hidden = false;
        byId('pdfMarkerLabel').focus();
        try {
            const data = await request('/api/piece-library/');
            if (dialogMarkerId !== marker.id || dialog.hidden) return;
            library.replaceChildren(new Option('Seleccione una pieza guardada', ''));
            for (const motor of data.pieces) library.append(new Option(motor.name, String(motor.id)));
            if (!data.pieces.length) library.options[0].textContent = 'No hay piezas guardadas. Puede usar la ficha vacía o importar del dispositivo.';
        } catch (error) { if (dialogMarkerId === marker.id) byId('pdfMarkerDialogStatus').textContent = error.message; }
    }

    function hideDialog() {
        dialog.hidden = true;
        dialogMarkerId = null;
        if (focusBeforeDialog?.isConnected) focusBeforeDialog.focus();
    }

    async function markerAction(action, success, openExcel = false) {
        const marker = selectedMarker();
        if (!marker || busy) return;
        const currentRevision = revision;
        clearError();
        setBusy(true);
        byId('pdfMarkerDialogStatus').textContent = 'Guardando…';
        try {
            const result = await action(marker);
            if (currentRevision !== revision || !appState.user) return;
            if (result.marker) {
                const index = plan.markers.findIndex((item) => item.id === marker.id);
                if (index >= 0) plan.markers[index] = result.marker;
            }
            if (result.deleted) {
                plan.markers = plan.markers.filter((item) => item.id !== marker.id);
                selectedId = null;
                hideDialog();
            }
            updateMarkers();
            byId('pdfMarkerDialogStatus').textContent = success;
            status(success);
            window.projectWorkspace?.dirty();
            if (openExcel && result.marker?.workbook) await openWorkbook(result.marker.workbook);
            return true;
        } catch (error) {
            byId('pdfMarkerDialogStatus').textContent = error.message;
            showError(error);
        } finally { setBusy(false); }
    }

    async function updateMarkerWithOfflineFallback(marker, payload) {
        if (marker.id >= 0) {
            try { return await post(marker.update_url, payload); }
            catch (error) {
                if (!plan?.is_draft || !window.relOffline?.projectUnavailable?.(error)) throw error;
            }
        }
        await window.relOffline.queuePlanMutation(plan, {
            op: 'update-marker', markerId: marker.id, url: marker.update_url, data: payload,
        });
        return { marker: { ...marker, ...payload } };
    }

    async function deleteMarkerWithOfflineFallback(marker) {
        if (marker.id >= 0) {
            try { return await post(marker.delete_url, {}); }
            catch (error) {
                if (!plan?.is_draft || !window.relOffline?.projectUnavailable?.(error)) throw error;
            }
        }
        await window.relOffline.queuePlanMutation(plan, {
            op: 'delete-marker', markerId: marker.id, url: marker.delete_url,
        });
        return { deleted: true };
    }

    async function placeMarker(position) {
        if (!plan || busy || mode !== 'add') return;
        const target = plan;
        const currentRevision = revision;
        const options = placementOptions;
        const placementError = window.planSectors?.placementError(options?.sector_id, position);
        if (placementError) {
            status(placementError);
            if (window.projectWorkspace?.full) window.projectWorkspace.reportStatus(placementError, true);
            return;
        }
        if (options?.reassignButtonId) {
            try {
                if (await moveMarker(options.reassignButtonId, {...position, sector_id: options.sector_id})) setMode('explore');
            } catch (error) { showError(error); }
            return;
        }
        if (!getPermissions().can_assign) return;
        const source = options?.origin === 'copy' ? target.markers.find(item => item.id === options.copy_button_id) : null;
        const isCurrent = () => currentRevision === revision && plan === target;
        let pieceWorkbook = null;
        clearError();
        setMode('explore');
        const named = Boolean((source ? source.label : options?.label || options?.name || '').trim());
        viewer.setPendingMarker({ ...position, number: target.markers.length + 1, named,
            color: source?.button_color || options?.button_color || defaultPlanButtonColor, scale: source?.button_scale ?? 1 });
        status('Confirmando el botón…');
        if (window.projectWorkspace?.full) window.projectWorkspace.reportStatus('Confirmando el botón…');
        const setAddButtonLoading = (active) => {
            for (const button of [byId('btnPdfAddMarker'), byId('fullscreenAddMarker')]) {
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
            let marker;
            try {
                const runCreate = () => (options
                    ? window.planExcel.createButton(target.markers_url, position, options)
                    : post(target.markers_url, position));
                const tracker = window.projectWorkspace?.trackAutoSaveUpload;
                const hasExcelUpload = Boolean(options?.file || options?.staged_file_id);
                ({ marker } = tracker
                    ? await tracker(target, {
                        label: hasExcelUpload ? 'Subiendo botón con Excel a la nube…' : 'Subiendo botón a la nube…',
                        doneLabel: hasExcelUpload ? 'Botón con Excel subido a la nube' : 'Botón subido a la nube',
                        anchor: (created) => {
                            const viewport = byId('pdfViewport');
                            const id = created?.marker?.id;
                            return (id && viewport.querySelector(`.pdf-plan-marker[data-pdf-marker-id="${id}"]`))
                                || viewport.querySelector('.plan-pin-pending')
                                || (window.projectWorkspace?.full ? byId('fullscreenAddMarker') : byId('btnPdfAddMarker'));
                        },
                    }, runCreate)
                    : await runCreate());
            } catch (error) {
                if (!isCurrent() || !target.is_draft || !window.relOffline?.projectUnavailable?.(error) || ['copy', 'piece', 'sheet'].includes(options?.origin)) {
                    throw error;
                }
                const { file, ...restOptions } = options || {};
                const category = (target.button_categories || []).find(item => String(item.id) === String(restOptions.category_id));
                const tempId = nextLocalMarkerId();
                await window.relOffline.queuePlanMutation(target, {
                    op: 'create-marker', tempId, url: target.markers_url, position,
                    options: options ? restOptions : null, file: file || null,
                });
                marker = {
                    id: tempId, page: position.page, x: position.x, y: position.y,
                    label: restOptions.label || restOptions.name || '',
                    sector_id: restOptions.sector_id ?? '',
                    category_id: restOptions.category_id || null,
                    category_name: category?.name || '',
                    button_color: restOptions.button_color || defaultPlanButtonColor,
                    button_scale: 1,
                    show_description: Boolean(restOptions.show_description),
                    descriptions: restOptions.descriptions || null,
                    maintenance: restOptions.maintenance || null,
                    maintenance_required: Boolean(category?.maintenance_required),
                    has_area: false, area_shape: 'ellipse', area_radius_x: null, area_radius_y: null,
                    area_color: 'rgba(59, 130, 246, 0.25)',
                    can_edit: true,
                    _localSheetFile: file || null,
                };
                if (!isCurrent()) return;
                viewer.setPendingMarker(null);
                target.markers.push(marker);
                selectedId = marker.id;
                updateMarkers();
                status('Botón guardado localmente.');
                if (window.projectWorkspace?.full) window.projectWorkspace.reportStatus('Botón guardado localmente.');
                window.projectWorkspace?.dirty();
                return;
            }
            if (!isCurrent()) return;
            if (!marker?.id) throw new Error('No se recibió la confirmación del botón.');
            viewer.setPendingMarker(null);
            target.markers.push(marker);
            selectedId = marker.id;
            updateMarkers();
            status('Botón creado y seleccionado. Pulse de nuevo para abrir su ficha.');
            if (window.projectWorkspace?.full) window.projectWorkspace.reportStatus('Botón creado y seleccionado.');
            window.projectWorkspace?.dirty();
            if (options?.origin === 'piece' && marker.page === page) pieceWorkbook = marker.workbook;
        } catch (error) {
            if (isCurrent()) {
                status('No se pudo confirmar la creación del botón.');
                showError(error);
            }
            } finally {
            setAddButtonLoading(false);
            if (isCurrent()) {
                viewer.setPendingMarker(null);
                setBusy(false);
            }
        }
        if (pieceWorkbook && isCurrent() && view.classList.contains('active')) await openWorkbook(pieceWorkbook);
    }

    async function moveMarker(id, position) {
        const marker = plan?.markers.find((item) => item.id === Number(id));
        if (!marker?.can_edit || busy || !getPermissions().can_change_pdf_plan) return false;
        const currentRevision = revision;
        setBusy(true);
        try {
            const result = await updateMarkerWithOfflineFallback(marker, position);
            if (currentRevision !== revision) return;
            Object.assign(marker, result.marker);
            selectedId = marker.id;
            const message = 'sector_id' in position ? 'Sector del botón actualizado.' : 'Posición del botón guardada.';
            status(message);
            if ('sector_id' in position) window.projectWorkspace?.reportStatus(message);
            window.projectWorkspace?.dirty();
            return true;
        } finally { if (currentRevision === revision) updateMarkers(); setBusy(false); }
    }

    async function openPlan(nextPlan, currentRevision, {versionChecked = false, resumeDraft = false} = {}) {
        // Start loading PDF.js while version check and working draft preparation run.
        viewer.library().catch(() => {});
        if (!resumeDraft) {
            if (versionChecked) window.planVersions.remember(nextPlan);
            else nextPlan = await window.planVersions.beforeOpen(nextPlan);
        }
        if (!nextPlan) return false;
        nextPlan = await window.projectWorkspace.preparePlan(nextPlan, { resumeDraft });
        if (currentRevision !== revision || !appState.user) return;
        const samePdf = !nextPlan._localSourceFile && Boolean(viewer.hasLoadedSource?.(nextPlan.source_url, nextPlan.source_revision || ''));
        const sourcePromise = samePdf
            ? Promise.resolve(null)
            : (nextPlan._localSourceFile
                ? Promise.resolve(nextPlan._localSourceFile)
                : (window.relOffline?.planSource(nextPlan).catch(() => null) || Promise.resolve(null)));
        closeAreaControls();
        hideDialog();
        if (!samePdf) editor.close(true);
        else editor.refreshLive?.(nextPlan);
        plan = nextPlan;
        if (!samePdf || (selectedId && !(plan.markers || []).some(item => item.id === selectedId))) {
            selectedId = null;
            byId('pdfSelectedMarker').hidden = true;
        }
        page = samePdf ? Math.max(1, Math.min(plan.pages?.length || 1, page || 1)) : 1;
        if (!samePdf) resetMarkerFilters();
        byId('pdfPlanSection').hidden = false;
        byId('pdfPlanName').textContent = plan.name;
        if (!samePdf) setMode('explore');
        setBusy(true);
        activateProject();
        try {
            const source = nextPlan._localSourceFile || await sourcePromise;
            if (currentRevision !== revision) return;
            const loaded = await viewer.load(nextPlan.source_url, nextPlan.markers, samePdf ? page : 1, source, nextPlan.source_revision || '');
            if (currentRevision !== revision || !loaded) {
                if (currentRevision === revision) {
                    byId('pdfPlanSection').hidden = true;
                    window.projectWorkspace?.deactivate('pdf');
                }
                return false;
            }
            updateMarkers();
            activateProject();
            if (!plan._fromOfflineCache) window.projectWorkspace?.keepOnDevice?.(plan, nextPlan._localSourceFile);
            status(plan.workbook_error || 'Plano listo. Puede recorrer sus páginas y añadir botones.');
            clearError();
            return true;
        } catch (error) {
            if (currentRevision === revision) {
                byId('pdfPlanSection').hidden = true;
                window.projectWorkspace?.deactivate('pdf');
                plan = null;
                showError(error);
            }
            return false;
        } finally { if (currentRevision === revision) setBusy(false); }
    }

    function reset({ closeEditor = true } = {}) {
        window.planExcel?.clearMinimizedDraft?.();
        window.projectWorkspace?.deactivate('pdf');
        revision += 1;
        closeAreaControls();
        hideDialog();
        if (closeEditor) editor.close(true);
        editor.clearCache?.();
        viewer.clear();
        plan = null;
        selectedId = null;
        page = 1;
        resetMarkerFilters();
        byId('pdfPlanSection').hidden = true;
        byId('pdfSelectedMarker').hidden = true;
        byId('pdfSavedList').replaceChildren();
        byId('pdfSavedList').hidden = true;
        status('');
        clearError();
        setBusy(false);
    }

    byId('btnGoToPdfSection').addEventListener('click', () => {
        if (!appState.user) return;
        switchView(view);
        activateProject();
        window.planExcel?.syncResumePill?.();
        if (!plan) status('Importe un PDF o abra uno guardado para comenzar.');
        else viewer.fit();
    });
    byId('btnPdfBack').addEventListener('click', () => { hideDialog(); switchView(viewMainMenu); window.planExcel?.syncResumePill?.(); });
    byId('btnPdfSaved').addEventListener('click', () => window.projectWorkspace?.showSaved());
    const PICKER_CONTEXT_KEY = 'planos.android.pickerContext';
    function clearPdfPickerContext() {
        try {
            const raw = localStorage.getItem(PICKER_CONTEXT_KEY);
            if (!raw) return;
            const parsed = JSON.parse(raw);
            if (parsed?.pickerKind === 'pdf-import') localStorage.removeItem(PICKER_CONTEXT_KEY);
        } catch (_) {}
    }
    function isPdfFile(file) {
        if (!file) return false;
        return String(file.name || '').toLowerCase().endsWith('.pdf') || String(file.type || '').toLowerCase() === 'application/pdf';
    }
    function normalizePdfFile(file) {
        if (String(file.name || '').toLowerCase().endsWith('.pdf')) return file;
        const base = String(file.name || 'plano').replace(/\.+$/, '') || 'plano';
        return new File([file], `${base}.pdf`, { type: 'application/pdf' });
    }
    async function readPdfBytes(file) {
        try {
            if (typeof file.arrayBuffer === 'function') {
                return new Uint8Array(await file.arrayBuffer());
            }
        } catch (error) {
            console.warn('[Importar PDF] arrayBuffer() falló; reintentando lectura por bloques.', error);
        }
        const chunks = [];
        let total = 0;
        const step = 256 * 1024;
        for (let start = 0; start < file.size; start += step) {
            const part = new Uint8Array(await file.slice(start, start + step).arrayBuffer());
            chunks.push(part);
            total += part.byteLength;
        }
        const merged = new Uint8Array(total);
        let offset = 0;
        for (const part of chunks) {
            merged.set(part, offset);
            offset += part.byteLength;
        }
        return merged;
    }
    async function importPdfFile(rawFile, preloadedBytes = null) {
        if (!rawFile || busy || !appState.user) return false;
        if (!isPdfFile(rawFile)) { showError('Solo se admiten archivos .pdf.'); return false; }
        const file = normalizePdfFile(rawFile);
        if (!file.size || file.size > 20 * 1024 * 1024) { showError('Seleccione un PDF con contenido y de hasta 20 MB.'); return false; }
        if (!navigator.onLine) { showError('Sin conexión con la nube. Necesitas conexión para importar y guardar un plano en la nube.'); return false; }
        const currentRevision = ++revision;
        setBusy(true);
        status('Importando y dibujando el PDF…');
        clearError();
        try {
            const pdfBytes = preloadedBytes instanceof Uint8Array ? preloadedBytes : await readPdfBytes(file);
            if (!pdfBytes.byteLength || pdfBytes.byteLength > 20 * 1024 * 1024) {
                throw new Error('El archivo PDF seleccionado no se pudo leer o supera los 20 MB.');
            }
            const uploadFile = new File([pdfBytes], file.name, { type: 'application/pdf' });
            let imported;
            try {
                imported = await upload('/api/pdf/plans/import/', uploadFile);
                imported._localSourceFile = pdfBytes;
                window.relOffline?.notifyCatalogChanged?.({ action: 'created', cloud_key: imported.cloud_key || '' });
            } catch (error) {
                if (!navigator.onLine) {
                    throw new Error('Sin conexión con la nube. Necesitas conexión para importar y guardar un plano en la nube.');
                }
                throw error;
            }
            const opened = await openPlan(imported, currentRevision, { versionChecked: true });
            if (opened) window.projectWorkspace?.trackImportedPlan?.(imported);
            return opened;
        }
        catch (error) { if (currentRevision === revision) { showError(error); status(''); } return false; }
        finally { setBusy(false); }
    }
    byId('btnImportPdf').addEventListener('click', () => {
        if (busy) return;
        if (appState.user?.id) {
            try {
                localStorage.setItem(PICKER_CONTEXT_KEY, JSON.stringify({
                    userId: appState.user.id,
                    pickerKind: 'pdf-import',
                    savedAt: Date.now(),
                }));
            } catch (_) {}
        }
        byId('pdfFileInput').click();
    });
    byId('pdfFileInput').addEventListener('change', async (event) => {
        clearPdfPickerContext();
        const file = event.target.files[0];
        let preloadedBytes = null;
        if (file && isPdfFile(file) && file.size > 0 && file.size <= 20 * 1024 * 1024) {
            try {
                preloadedBytes = await readPdfBytes(file);
            } catch (error) {
                console.warn('[Importar PDF] No se pudo precargar el PDF antes de limpiar el selector.', error);
            }
        }
        event.target.value = '';
        await importPdfFile(file, preloadedBytes);
    });
    byId('btnPdfClosePlan').addEventListener('click', reset);
    byId('btnPdfAddMarker').addEventListener('click', () => setMode('add'));
    byId('btnPdfMoveMarker').addEventListener('click', () => setMode(mode === 'move' ? 'explore' : 'move'));
    byId('btnPdfZoomIn').addEventListener('click', () => viewer.zoom(1.35));
    byId('btnPdfZoomOut').addEventListener('click', () => viewer.zoom(1 / 1.35));
    byId('btnPdfFit').addEventListener('click', () => viewer.fit());
    markerSearch?.addEventListener('input', () => {
        markerSearchQuery = markerSearch.value;
        renderMarkerList();
    });
    markerSearch?.addEventListener('keydown', (event) => {
        if (event.key === 'Escape' && markerSearch.value) {
            event.stopPropagation();
            markerSearch.value = '';
            markerSearchQuery = '';
            renderMarkerList();
        }
    });
    markerCategoryFilter?.addEventListener('change', () => {
        markerCategoryId = markerCategoryFilter.value;
        renderMarkerList();
    });
    byId('btnPdfCloseMarkerDialog').addEventListener('click', hideDialog);
    byId('btnPdfSaveMarkerLabel').addEventListener('click', () => markerAction(
        (marker) => updateMarkerWithOfflineFallback(marker, { label: byId('pdfMarkerLabel').value }), 'Nombre del botón guardado.',
    ));

    const areaPanel = byId('pdfAreaPanel');
    const areaToggle = byId('btnPdfAdjustArea');
    const areaEnabled = byId('pdfMarkerHasArea');
    const radiusFields = byId('pdfMarkerAreaSection');
    const radiusX = byId('pdfMarkerRadiusX'), radiusY = byId('pdfMarkerRadiusY');
    const lockRadius = byId('pdfMarkerLockRadius');
    let areaMarkerId = null;

    function closeAreaControls() {
        if (areaPanel.hidden) return;
        viewer.setMarkers(plan?.markers || []);
        viewer.select(selectedId);
        areaMarkerId = null;
        areaPanel.hidden = true;
        areaToggle.setAttribute('aria-expanded', 'false');
    }

    function previewArea() {
        if (areaPanel.hidden) return;
        radiusFields.hidden = !areaEnabled.checked;
        byId('pdfMarkerRadiusXVal').textContent = radiusX.value + '%';
        byId('pdfMarkerRadiusYVal').textContent = radiusY.value + '%';
        viewer.previewMarkerArea(areaMarkerId, areaEnabled.checked, Number(radiusX.value) / 100, Number(radiusY.value) / 100);
    }

    function openAreaControls() {
        const marker = selectedMarker();
        if (!marker?.can_edit || marker.page !== page || busy || !getPermissions().can_change_pdf_plan) return;
        if (!areaPanel.hidden) { closeAreaControls(); return; }
        areaMarkerId = marker.id;
        radiusX.value = Math.round((marker.area_radius_x || .05) * 1000) / 10;
        radiusY.value = Math.round((marker.area_radius_y || marker.area_radius_x || .05) * 1000) / 10;
        lockRadius.checked = radiusX.value === radiusY.value;
        areaEnabled.checked = true;
        byId('pdfAreaMarkerName').textContent = markerName(marker);
        areaPanel.hidden = false;
        areaToggle.setAttribute('aria-expanded', 'true');
        previewArea();
        areaPanel.scrollIntoView({ block: 'nearest' });
    }

    async function saveAreaControls(close = true) {
        if (areaPanel.hidden) return true;
        if (areaMarkerId !== selectedId || busy || !getPermissions().can_change_pdf_plan) return false;
        const saved = await markerAction(marker => updateMarkerWithOfflineFallback(marker, {
            has_area: areaEnabled.checked, area_radius_x: Number(radiusX.value) / 100, area_radius_y: Number(radiusY.value) / 100,
        }), 'Radio actualizado en el plano.');
        if (saved && close) closeAreaControls();
        return Boolean(saved);
    }

    areaToggle.addEventListener('click', openAreaControls);
    areaEnabled.addEventListener('change', previewArea);
    for (const control of [areaEnabled, radiusX, radiusY]) control.addEventListener('change', () => {
        if (plan?.auto_save && !plan.is_draft) saveAreaControls(false);
    });
    lockRadius.addEventListener('change', () => {
        if (lockRadius.checked) radiusY.value = radiusX.value;
        previewArea();
    });
    for (const [input, other] of [[radiusX, radiusY], [radiusY, radiusX]]) {
        input.addEventListener('input', () => {
            if (lockRadius.checked) other.value = input.value;
            previewArea();
        });
    }
    byId('btnPdfCancelMarkerArea').addEventListener('click', closeAreaControls);
    byId('btnPdfSaveMarkerArea').addEventListener('click', () => saveAreaControls(true));
    byId('btnPdfAssignLibrary').addEventListener('click', () => {
        const id = library.value;
        if (!id) { byId('pdfMarkerDialogStatus').textContent = 'Seleccione un Excel de la biblioteca.'; return; }
        markerAction((marker) => post(marker.assign_url, { saved_motor_id: Number(id) }), 'Copia del motor guardado asignada.', true);
    });
    const pdfExcelFileInput = byId('pdfExcelFileInput');
    pdfExcelFileInput.accept = window.workbookFields.buttonUploadAccept;
    byId('btnPdfAssignDevice').addEventListener('click', () => pdfExcelFileInput.click());
    pdfExcelFileInput.addEventListener('change', (event) => {
        const file = event.target.files[0];
        event.target.value = '';
        if (!file) return;
        markerAction(async (marker) => {
            const prepared = await window.workbookFields.normalizeButtonUpload(file);
            const tracker = window.projectWorkspace?.trackAutoSaveUpload;
            return tracker
                ? tracker(plan, {
                    label: 'Subiendo Excel del botón a la nube…',
                    doneLabel: 'Excel del botón subido a la nube',
                    anchor: () => byId('pdfViewport').querySelector(`.pdf-plan-marker[data-pdf-marker-id="${marker.id}"]`) || byId('btnPdfAssignDevice'),
                }, () => upload(marker.assign_url, prepared))
                : upload(marker.assign_url, prepared);
        }, 'Ficha asignada. Se incluye al guardar el plano.', true);
    });
    byId('btnPdfUnlinkWorkbook').addEventListener('click', () => markerAction(
        (marker) => post(marker.update_url, { workbook_id: null }), 'Nueva ficha vacía asignada al botón.', true,
    ));
    async function deleteSelectedMarker() {
        const marker = selectedMarker();
        if (!marker?.can_edit || busy || !getPermissions().can_delete_pdf_marker) return;
        const currentPlan = plan;
        if (!(await window.confirmAppAction('Eliminar botón', `¿Eliminar el botón «${markerName(marker)}» del plano?`, 'Eliminar botón', { danger: true }))) return;
        if (plan !== currentPlan || selectedMarker() !== marker || busy || !(await editor.requestClose())) return;
        if (plan !== currentPlan || selectedMarker() !== marker) return;
        await markerAction((marker) => deleteMarkerWithOfflineFallback(marker), 'Botón eliminado.');
        setMode('explore');
    }
    byId('btnPdfDeleteMarker').addEventListener('click', deleteSelectedMarker);
    function updatePermissions() {
        const permissions = getPermissions();
        byId('btnGoToPdfSection').hidden = !appState.user;
        byId('btnPdfMoveMarker').hidden = !permissions.can_change_pdf_plan;
        byId('btnPdfAddMarker').hidden = !permissions.can_assign;
        byId('btnPdfDeleteMarker').hidden = !permissions.can_delete_pdf_marker;
        byId('btnRenamePdfPlan').hidden = !plan || !permissions.can_change_pdf_plan;
        byId('btnDeletePdfPlan').hidden = !plan || !permissions.can_delete_pdf_plan;
        if (!permissions.can_change_pdf_plan && mode === 'move') setMode('explore');
    }
    byId('btnRenamePdfPlan').addEventListener('click', async () => {
        if (!plan || busy) return;
        const name = window.prompt('Nombre del plano guardado', plan.name);
        if (name === null || name === plan.name) return;
        setBusy(true);
        try {
            try {
                const updated = await post(plan.update_url, { name });
                plan.name = updated.name;
                window.projectWorkspace?.dirty();
            } catch (error) {
                if (!plan?.is_draft || !window.relOffline?.projectUnavailable?.(error)) throw error;
                const cleaned = name.trim();
                if (!cleaned || cleaned.length > 255) throw new Error('El nombre del plano no es válido.');
                await window.relOffline.queuePlanMutation(plan, { op: 'rename-plan', url: plan.update_url, data: { name: cleaned } });
                plan.name = cleaned;
                window.projectWorkspace?.dirty();
            }
            byId('pdfPlanName').textContent = plan.name;
            window.projectWorkspace?.update();
        } catch (error) { showError(error); }
        finally { setBusy(false); }
    });
    dialog.addEventListener('click', (event) => { if (event.target === dialog && !busy) hideDialog(); });
    dialog.addEventListener('keydown', (event) => {
        if (event.key === 'Escape' && !busy) { event.preventDefault(); hideDialog(); }
        if (event.key !== 'Tab') return;
        const controls = [...dialog.querySelectorAll('button,input,select')].filter((element) => !element.disabled && element.getClientRects().length);
        const first = controls[0], last = controls.at(-1);
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    });
    window.pdfWorkflow = {
        reset,
        get currentPlan() { return plan; },
        select(id) { return selectMarker(id, false); },
        deselect: deselectMarker,
        editButtonDetails(marker, mode = 'description') { return showButtonDetails(marker, mode); },
        async restorePicker(_context, file) {
            if (!appState.user) return false;
            switchView(view);
            activateProject();
            return importPdfFile(file);
        },
        removeDeleted(id, identity = null) {
            if (!plan) return;
            const keyA = identity?.cloud_key || '', keyB = plan.cloud_key || '';
            const origA = identity?.cloud_origin || '', origB = plan.cloud_origin || '';
            if (keyA && keyB && keyA !== keyB) return;
            if (origA && origB && origA !== origB) return;
            const matchById = plan.id === id || plan.original_plan_id === id;
            const matchByKey = Boolean(keyA && keyB && keyA === keyB);
            const matchByOrigin = Boolean(origA && origB && origA === origB);
            if (!matchById && !matchByKey && !matchByOrigin) return;
            const documentId = editor.metadata?.id;
            const closeEditor = Boolean(documentId && (plan.workbook?.id === documentId || plan.listing?.id === documentId || plan.markers.some(marker => marker.workbook?.id === documentId)));
            reset({ closeEditor });
        },
        permissionsChanged: updatePermissions,
        swapPlan(nextPlan) {
            if (!nextPlan) return;
            closeAreaControls();
            hideDialog();
            plan = nextPlan;
            if (!plan.markers.some(marker => marker.id === selectedId)) selectedId = null;
            setMode('explore');
            refreshLive();
            activateProject();
        },
        canLeave() { return editor.requestClose(); },
        async open(nextPlan, options) {
            switchView(view);
            return openPlan(nextPlan, ++revision, options);
        },
    };

    function refreshLive() {
        if (!plan) return;
        byId('pdfPlanName').textContent = plan.name;
        if (selectedId && !plan.markers.some(marker => marker.id === selectedId)) selectedId = null;
        updateMarkers();
        updatePermissions();
    }

    function activateProject() {
        if (plan && view.classList.contains('active')) {
            window.projectWorkspace?.activate({ kind: 'pdf', plan, viewport, viewer, setMode, moveButton: moveMarker,
                areaPanel, applyArea: () => saveAreaControls(true), refresh: refreshLive, isBusy: () => busy });
            updateSelection();
        }
    }
})();
