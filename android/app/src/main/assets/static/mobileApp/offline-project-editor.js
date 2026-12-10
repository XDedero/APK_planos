(() => {
    const { buttonUploadAccept, normalizeButtonUpload } = window.workbookFields;
    const dialog = document.createElement('dialog');
    dialog.className = 'pwa-panel offline-project-editor';
    dialog.setAttribute('aria-labelledby', 'offlineProjectTitle');
    dialog.innerHTML = `
        <h2 id="offlineProjectTitle">Plano en este dispositivo</h2>
        <fieldset>
            <label>Nombre del plano <input type="text" name="name" maxlength="255" required></label>
            <div class="offline-project-tools">
                <button type="button" name="add">Agregar botón</button>
                <button type="button" name="move">Mover botones</button>
                <button type="button" name="sector">Dibujar sector rectangular</button>
                <label>Página <select name="page"></select></label>
                <button type="button" name="zoomIn" aria-label="Ampliar">+</button>
                <button type="button" name="zoomOut" aria-label="Alejar">−</button>
            </div>
            <div class="offline-project-viewport"></div>
            <div class="offline-project-tools">
                <label>Botón <select name="marker"></select></label>
                <label>Nombre del botón <input type="text" name="label" maxlength="120"></label>
                <label>Ficha Excel <input type="file" name="sheet" accept="${buttonUploadAccept}"></label>
                <span data-file="sheet"></span>
                <button type="button" name="removeMarker">Eliminar botón</button>
            </div>
            <div class="offline-project-tools">
                <label>Sector <select name="selectedSector"></select></label>
                <label>Nombre del sector <input type="text" name="sectorName" maxlength="120"></label>
                <button type="button" name="removeSector">Eliminar sector</button>
                <label>Listado Excel <input type="file" name="listing" accept=".xlsx"></label>
                <span data-file="listing"></span>
            </div>
        </fieldset>
        <p role="status" aria-live="polite"></p>
        <div class="pwa-actions">
            <button type="button" name="save" class="btn btn-primary">Guardar plano</button>
            <button type="button" name="close" class="btn btn-outline-secondary">Cerrar</button>
        </div>`;
    document.body.append(dialog);
    const control = name => dialog.querySelector(`[name="${name}"]`);
    const status = text => { dialog.querySelector('[role="status"]').textContent = text; };
    const fields = dialog.querySelector('fieldset');
    const viewport = dialog.querySelector('.offline-project-viewport');
    let row, busy = false, loaded = false, selected = 0, selectedSector = '', mode = '', corner, textWrite;

    const viewer = new PdfPlanViewer(viewport, {
        pdfjsUrl: document.getElementById('pdfViewport').dataset.pdfjsUrl,
        workerUrl: document.getElementById('pdfViewport').dataset.workerUrl,
        onError: error => status(error.message),
        onPageChange({page, pageCount}) {
            control('page').replaceChildren(...Array.from({length: pageCount}, (_, index) => new Option(index + 1, index + 1)));
            control('page').value = page;
            corner = null;
        },
        onSelect(id) {
            selected = Number(id);
            render();
        },
        onPlace(point) {
            if (busy) return;
            if (mode === 'sector') return placeSector(point);
            if (row.markers.length >= 5000) { status('El plano admite hasta 5.000 botones.'); return; }
            selected = Math.max(0, ...row.markers.map(marker => marker.id)) + 1;
            setMode('');
            return write({markers: [...row.markers, {...point, id: selected, label: '', can_edit: true}]});
        },
        onMove(id, point) {
            if (busy) return false;
            return write({markers: row.markers.map(marker => marker.id === id ? {...marker, ...point} : marker)});
        },
    });

    function setMode(next) {
        mode = next;
        corner = null;
        viewer.setPlacing(next === 'add' || next === 'sector');
        viewer.setMoving(next === 'move');
        for (const [name, value] of [['add', 'add'], ['move', 'move'], ['sector', 'sector']]) {
            control(name).setAttribute('aria-pressed', String(next === value));
        }
    }

    function paintSectors() {
        viewer.stage.querySelectorAll('.offline-project-sector').forEach(element => element.remove());
        if (!viewer.page) return;
        for (const sector of row?.sectors || []) {
            if (sector.page !== viewer.pageNumber) continue;
            const element = document.createElement('div');
            element.className = 'offline-project-sector';
            const {width, height} = viewer.page.getViewport({scale: 1});
            const unit = Math.max(width, height) / 1000;
            Object.assign(element.style, {
                left: `${(sector.x - sector.width / 2) * unit / width * 100}%`,
                top: `${(sector.y - sector.height / 2) * unit / height * 100}%`,
                width: `${sector.width * unit / width * 100}%`,
                height: `${sector.height * unit / height * 100}%`,
            });
            viewer.stage.append(element);
        }
    }

    function placeSector(point) {
        if (row.sectors.length >= 200) { status('El plano admite hasta 200 sectores.'); return; }
        if (!corner || corner.page !== point.page) {
            corner = point;
            status('Marca la esquina opuesta del sector.');
            return;
        }
        const {width, height} = viewer.page.getViewport({scale: 1});
        const unit = Math.max(width, height) / 1000;
        const sector = {
            id: window.relOffline.newToken(), page: point.page, name: `Sector ${row.sectors.length + 1}`,
            shape: 'rectangle', color: '#2563eb', rotation: 0,
            x: (point.x + corner.x) * width / (2 * unit), y: (point.y + corner.y) * height / (2 * unit),
            width: Math.abs(point.x - corner.x) * width / unit, height: Math.abs(point.y - corner.y) * height / unit,
        };
        if (Math.min(sector.width, sector.height) < 1) { status('Marca una esquina más alejada.'); return; }
        selectedSector = sector.id;
        setMode('');
        return write({sectors: [...row.sectors, sector]});
    }

    function render() {
        const marker = row.markers.find(item => item.id === selected);
        const sector = row.sectors.find(item => item.id === selectedSector);
        control('name').value = row.name;
        control('marker').replaceChildren(new Option('Seleccionar', ''), ...row.markers.map((item, index) => new Option(item.label || `Botón ${index + 1}`, item.id)));
        control('marker').value = marker?.id || '';
        control('selectedSector').replaceChildren(new Option('Seleccionar', ''), ...row.sectors.map(item => new Option(item.name, item.id)));
        control('selectedSector').value = sector?.id || '';
        control('sectorName').value = sector?.name || '';
        control('sectorName').disabled = control('removeSector').disabled = !sector;
        control('label').value = marker?.label || '';
        for (const name of ['label', 'sheet', 'removeMarker']) control(name).disabled = !marker;
        dialog.querySelector('[data-file="sheet"]').textContent = marker?.sheet?.name || '';
        dialog.querySelector('[data-file="listing"]').textContent = row.listing?.name || '';
        viewer.setMarkers(row.markers.map(marker => ({...marker, workbook: Boolean(marker.sheet)})));
        viewer.select(marker?.id ?? null);
    }

    function setBusy(value, allowActions = false) {
        busy = value;
        fields.disabled = value || !loaded;
        control('save').disabled = !loaded || (value && !allowActions);
        control('close').disabled = value && !allowActions;
    }

    async function write(fields, publish = false, fromText = false) {
        const current = row;
        setBusy(true, fromText);
        try {
            const next = await window.relOffline.updateProjectDraft(current, {editing: true, ...fields});
            if (!dialog.open || row !== current) return false;
            row = next;
            render();
            if (publish) {
                dialog.close();
                document.getElementById('pdfStatus').textContent = 'Guardado en este dispositivo · Pendiente de sincronizar';
                window.relPWA.message('Guardado en este dispositivo · Pendiente de sincronizar');
                window.relOffline.sync().catch(() => {});
            } else status('Borrador guardado en este dispositivo.');
            return true;
        } catch (error) {
            if (!dialog.open || row !== current) return false;
            render();
            status(error.message);
            return false;
        } finally {
            setBusy(false);
        }
    }

    function changeMarker(fields, fromText = false, markerId = selected) {
        return write({markers: row.markers.map(marker => marker.id === markerId ? {...marker, ...fields} : marker)}, false, fromText);
    }
    function excel(input, save) {
        const file = input.files[0];
        input.value = '';
        if (!file) return;
        if (!/\.xlsx$/i.test(file.name) || !file.size || file.size > 20 * 1024 * 1024) {
            status('Selecciona un Excel .xlsx con contenido y de hasta 20 MB.');
            return;
        }
        return save(file);
    }
    viewport.addEventListener('plan-view-changed', paintSectors);
    control('add').onclick = () => { setMode('add'); status('Toca la posición del botón en el plano.'); };
    control('move').onclick = () => { setMode('move'); status('Arrastra el botón que quieres mover.'); };
    control('sector').onclick = () => { setMode('sector'); status('Marca la primera esquina del sector.'); };
    control('page').onchange = event => viewer.setPage(Number(event.target.value)).catch(error => status(error.message));
    control('zoomIn').onclick = () => viewer.zoom(1.35);
    control('zoomOut').onclick = () => viewer.zoom(1 / 1.35);
    control('name').onchange = event => { textWrite = write({name: event.target.value.trim() || row.name}, false, true); };
    control('listing').onchange = event => excel(event.target, listing => write({listing}));
    control('marker').onchange = event => { selected = Number(event.target.value); render(); };
    control('label').onchange = event => { textWrite = changeMarker({label: event.target.value}, true); };
    control('sheet').onchange = async ({target: input}) => {
        const file = input.files[0];
        input.value = '';
        if (!file) return;
        const markerId = selected;
        const token = row.token;
        await textWrite;
        if (!dialog.open || row?.token !== token || busy) return;
        const current = row;
        setBusy(true);
        status('Preparando el archivo…');
        try {
            const sheet = await normalizeButtonUpload(file);
            if (dialog.open && row === current) await changeMarker({sheet}, false, markerId);
        } catch (error) {
            if (row === current) status(error.message);
        } finally {
            if (row === current) setBusy(false);
        }
    };
    control('removeMarker').onclick = () => write({markers: row.markers.filter(marker => marker.id !== selected)});
    control('selectedSector').onchange = event => { selectedSector = event.target.value; render(); };
    control('sectorName').onchange = event => {
        const name = event.target.value.trim();
        if (name) textWrite = write({sectors: row.sectors.map(sector => sector.id === selectedSector ? {...sector, name} : sector)}, false, true);
        else render();
    };
    control('removeSector').onclick = () => write({sectors: row.sectors.filter(sector => sector.id !== selectedSector)});
    control('save').onclick = async () => {
        const stored = await textWrite;
        textWrite = undefined;
        if (stored === false || !dialog.open || busy) return;
        await write({name: control('name').value.trim() || row.name, editing: false, conflict: null}, true);
    };
    control('close').onclick = async () => { await textWrite; if (dialog.open && !busy) dialog.close(); };
    dialog.addEventListener('cancel', event => { if (busy) event.preventDefault(); });
    dialog.addEventListener('close', () => { loaded = false; viewer.clear(); row = null; });
    window.addEventListener('app-user-changed', () => {
        if (row && row.user !== appState.user?.id) dialog.close();
    });
    window.offlineProjectEditor = {
        async open(draft) {
            row = draft;
            textWrite = undefined;
            selected = 0;
            selectedSector = '';
            loaded = false;
            setMode('');
            dialog.showModal();
            setBusy(true);
            status(draft.conflict || 'Guardado en este dispositivo. Pulsa Guardar plano para dejarlo pendiente de sincronizar.');
            try {
                loaded = await viewer.load('', [], 1, draft.file);
                if (loaded) render();
            } finally {
                setBusy(false);
            }
        },
    };
})();
