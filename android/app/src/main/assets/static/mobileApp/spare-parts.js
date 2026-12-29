/* Spare parts inventory management view inside the PWA. */
(() => {
    const byId = id => document.getElementById(id);
    const view = byId('viewSpareInventory');
    if (!view) return;

    const btnOpen = byId('btnSpareInventory');
    const btnBack = byId('btnSpareInventoryBack');
    const btnNew = byId('btnNewSparePart');
    const searchInput = byId('sparePartsSearch');
    const mandatoryFilter = byId('sparePartsMandatoryFilter');
    const categoryFilter = byId('sparePartsCategoryFilter');
    const lowStockFilter = byId('sparePartsLowStockOnly');
    const listEl = byId('sparePartsList');
    const statusEl = byId('sparePartsStatus');
    const errorEl = byId('sparePartsError');

    const formModalEl = byId('modalSparePartForm');
    const formEl = byId('sparePartForm');
    const formModal = formModalEl ? bootstrap.Modal.getOrCreateInstance(formModalEl) : null;
    const adjustModalEl = byId('modalSparePartAdjust');
    const adjustForm = byId('sparePartAdjustForm');
    const adjustModal = adjustModalEl ? bootstrap.Modal.getOrCreateInstance(adjustModalEl) : null;

    let parts = [];
    let categories = [];
    let canManage = false;
    let searchTimer = null;
    let epoch = 0;
    let movementsEpoch = 0;
    let editingPart = null;
    let editingOriginalStock = null;
    let editingOriginalTracking = false;
    let adjustingPart = null;
    let openOnLogin = new URLSearchParams(location.search).get('inventario') === '1';

    async function request(url, options = {}) {
        const headers = new Headers(options.headers || {});
        if (options.method && options.method !== 'GET') headers.set('X-CSRFToken', csrfToken());
        const response = await fetch(url, { credentials: 'same-origin', cache: 'no-store', ...options, headers });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            if (response.status === 401) window.appAuth?.expire?.();
            throw new Error(data.error || 'No se pudo completar la operación con el inventario.');
        }
        return data;
    }

    const postJson = (url, payload) => request(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
    });

    function showError(message = '') {
        if (!errorEl) return;
        errorEl.textContent = message;
        errorEl.hidden = !message;
    }

    function updateSummary(summary = {}) {
        byId('spareSummaryTotal').textContent = String(summary.total ?? parts.length);
        byId('spareSummaryMandatory').textContent = String(summary.mandatory ?? parts.filter(p => p.is_mandatory).length);
        byId('spareSummaryLow').textContent = String(summary.low_stock ?? parts.filter(p => p.is_low_stock).length);
    }

    function populateCategorySelects() {
        const currentFilter = categoryFilter.value;
        categoryFilter.replaceChildren(
            new Option('Todas las categorías', ''),
            new Option('Sin categoría', 'none'),
        );
        for (const cat of categories) categoryFilter.add(new Option(cat.name, cat.id));
        if ([...categoryFilter.options].some(o => o.value === currentFilter)) categoryFilter.value = currentFilter;

        const formCat = byId('sparePartCategory');
        if (formCat) {
            const prev = formCat.value;
            formCat.replaceChildren(new Option('Sin categoría', ''));
            for (const cat of categories) formCat.add(new Option(cat.name, cat.id));
            if ([...formCat.options].some(o => o.value === prev)) formCat.value = prev;
        }
    }

    function stockBadgeText(part) {
        if (part.stock === null) return 'Sin control de stock';
        if (part.stock === 0) return `Agotado (0 · mín. ${part.min_stock ?? '-'})`;
        if (part.is_low_stock) return `Stock bajo (${part.stock} / mín. ${part.min_stock})`;
        if (part.min_stock !== null) return `Stock: ${part.stock} (mín. ${part.min_stock})`;
        return `Stock: ${part.stock}`;
    }

    function renderList() {
        listEl.replaceChildren();
        if (!parts.length) {
            statusEl.textContent = 'No se encontraron repuestos con los filtros actuales.';
            return;
        }
        statusEl.textContent = `${parts.length} repuesto(s) en inventario.`;
        const frag = document.createDocumentFragment();
        for (const part of parts) {
            const card = document.createElement('article');
            card.className = 'spare-part-card';
            if (part.stock_state === 'out') card.classList.add('is-out-of-stock');
            else if (part.stock_state === 'low') card.classList.add('is-low-stock');

            const header = document.createElement('div');
            header.className = 'd-flex justify-content-between align-items-start gap-2';
            const title = document.createElement('strong');
            title.textContent = part.code ? `${part.name} (${part.code})` : part.name;
            header.append(title);

            const badges = document.createElement('div');
            badges.className = 'spare-part-badges';

            const typeBadge = document.createElement('span');
            typeBadge.className = part.is_mandatory ? 'badge text-bg-primary' : 'badge text-bg-secondary';
            typeBadge.textContent = part.is_mandatory ? 'Obligatorio' : 'No obligatorio';
            badges.append(typeBadge);

            const stockBadge = document.createElement('span');
            stockBadge.className = part.stock_state === 'out'
                ? 'badge text-bg-danger'
                : part.stock_state === 'low'
                    ? 'badge text-bg-warning text-dark'
                    : part.stock === null
                        ? 'badge text-bg-light border text-secondary'
                        : 'badge text-bg-success';
            stockBadge.textContent = stockBadgeText(part);
            badges.append(stockBadge);

            if (part.category_name) {
                const catBadge = document.createElement('span');
                catBadge.className = 'badge text-bg-light border';
                catBadge.textContent = part.category_name;
                badges.append(catBadge);
            }

            if (part.stock !== null) {
                const alertBadge = document.createElement('span');
                alertBadge.className = part.alert_enabled ? 'badge text-bg-info text-dark' : 'badge text-bg-light border text-muted';
                alertBadge.textContent = part.alert_enabled ? 'Alerta activa' : 'Sin alerta';
                badges.append(alertBadge);
            }

            card.append(header, badges);
            if (part.description) {
                const desc = document.createElement('p');
                desc.className = 'small text-secondary mb-1';
                desc.textContent = part.description;
                card.append(desc);
            }

            if (canManage) {
                const actions = document.createElement('div');
                actions.className = 'spare-part-actions';

                if (part.stock !== null) {
                    const adjustBtn = document.createElement('button');
                    adjustBtn.type = 'button';
                    adjustBtn.className = 'btn btn-sm btn-outline-success';
                    adjustBtn.textContent = 'Reponer / Stock';
                    adjustBtn.onclick = () => openAdjustModal(part);
                    actions.append(adjustBtn);
                }

                const editBtn = document.createElement('button');
                editBtn.type = 'button';
                editBtn.className = 'btn btn-sm btn-outline-primary';
                editBtn.textContent = 'Editar';
                editBtn.onclick = () => openFormModal(part);
                actions.append(editBtn);

                const delBtn = document.createElement('button');
                delBtn.type = 'button';
                delBtn.className = 'btn btn-sm btn-outline-danger';
                delBtn.textContent = 'Eliminar';
                delBtn.onclick = () => deletePart(part);
                actions.append(delBtn);

                card.append(actions);
            }
            frag.append(card);
        }
        listEl.append(frag);
    }

    async function load() {
        const currentEpoch = ++epoch;
        showError();
        statusEl.textContent = 'Cargando inventario…';
        try {
            const url = new URL('/api/spare-parts/', location.origin);
            const q = searchInput.value.trim();
            if (q) url.searchParams.set('q', q);
            if (mandatoryFilter.value) url.searchParams.set('mandatory', mandatoryFilter.value);
            if (categoryFilter.value) url.searchParams.set('filter_category', categoryFilter.value);
            if (lowStockFilter.checked) url.searchParams.set('stock_state', 'low');
            const data = await request(url.toString());
            if (currentEpoch !== epoch) return;
            parts = data.parts || [];
            categories = data.categories || [];
            canManage = Boolean(data.can_manage);
            if (btnNew) btnNew.hidden = !canManage;
            populateCategorySelects();
            updateSummary(data.summary);
            renderList();
        } catch (error) {
            if (currentEpoch !== epoch) return;
            statusEl.textContent = '';
            showError(error.message);
        }
    }

    function syncFormRules() {
        const mandatory = byId('sparePartType').value === 'required';
        const trackCheckbox = byId('sparePartTrackStock');
        const stockSection = byId('sparePartStockSection');
        const stockInput = byId('sparePartStock');
        const minInput = byId('sparePartMinStock');
        const alertCheckbox = byId('sparePartAlertEnabled');
        const ruleHint = byId('sparePartRuleHint');

        if (mandatory) {
            trackCheckbox.checked = true;
            trackCheckbox.disabled = true;
            stockSection.hidden = false;
            stockInput.disabled = false;
            stockInput.required = true;
            alertCheckbox.checked = true;
            alertCheckbox.disabled = true;
            minInput.disabled = false;
            minInput.required = true;
            ruleHint.textContent = 'Los repuestos obligatorios siempre exigen stock, límite mínimo y envían alerta automática.';
        } else {
            trackCheckbox.disabled = false;
            const tracking = trackCheckbox.checked;
            stockSection.hidden = !tracking;
            stockInput.disabled = !tracking;
            stockInput.required = tracking;
            if (!tracking) {
                alertCheckbox.checked = false;
                alertCheckbox.disabled = true;
                minInput.disabled = true;
                minInput.required = false;
                ruleHint.textContent = 'Este repuesto no obligatorio no llevará control de stock ni generará alertas.';
            } else {
                alertCheckbox.disabled = false;
                minInput.disabled = false;
                minInput.required = alertCheckbox.checked;
                ruleHint.textContent = alertCheckbox.checked
                    ? 'Controlará stock opcional y enviará alerta cuando llegue o baje de la cantidad límite.'
                    : 'Controlará stock opcional sin enviar alertas automáticas.';
            }
        }
    }

    function openFormModal(part = null) {
        if (!formModal) return;
        editingPart = part;
        byId('sparePartFormError').textContent = '';
        byId('sparePartModalTitle').textContent = part ? 'Editar repuesto' : 'Añadir repuesto';
        byId('sparePartName').value = part?.name || '';
        byId('sparePartCode').value = part?.code || '';
        byId('sparePartDescription').value = part?.description || '';
        byId('sparePartCategory').value = part?.category_id || '';
        const mandatory = part ? part.is_mandatory : true;
        byId('sparePartType').value = mandatory ? 'required' : 'optional';
        const tracking = part ? part.stock !== null : true;
        byId('sparePartTrackStock').checked = tracking;
        byId('sparePartStock').value = part?.stock ?? '';
        editingOriginalStock = part ? part.stock : null;
        editingOriginalTracking = tracking;
        byId('sparePartMinStock').value = part?.min_stock ?? '';
        byId('sparePartAlertEnabled').checked = part ? part.alert_enabled : true;
        syncFormRules();
        formModal.show();
    }

    async function submitForm(event) {
        event.preventDefault();
        const errBox = byId('sparePartFormError');
        const submitBtn = byId('btnSaveSparePart');
        errBox.textContent = '';
        const mandatory = byId('sparePartType').value === 'required';
        const tracking = mandatory || byId('sparePartTrackStock').checked;
        const alertEnabled = mandatory ? true : (tracking && byId('sparePartAlertEnabled').checked);
        const rawStock = byId('sparePartStock').value.trim();
        const rawMin = byId('sparePartMinStock').value.trim();
        const nextStock = tracking ? (rawStock === '' ? null : Number(rawStock)) : null;
        const payload = {
            action: editingPart ? 'update' : 'create',
            id: editingPart?.id,
            name: byId('sparePartName').value.trim(),
            code: byId('sparePartCode').value.trim(),
            description: byId('sparePartDescription').value.trim(),
            category_id: byId('sparePartCategory').value || null,
            is_mandatory: mandatory,
            min_stock: tracking && rawMin !== '' ? Number(rawMin) : null,
            alert_enabled: alertEnabled,
        };
        if (!editingPart || tracking !== editingOriginalTracking || nextStock !== editingOriginalStock) {
            payload.stock = nextStock;
        }
        submitBtn.disabled = true;
        try {
            await postJson('/api/spare-parts/manage/', payload);
            formModal.hide();
            document.dispatchEvent(new CustomEvent('spare-parts:changed'));
            await load();
        } catch (error) {
            errBox.textContent = error.message;
        } finally {
            submitBtn.disabled = false;
        }
    }

    async function deletePart(part) {
        const ok = await window.confirmAppAction?.(
            'Eliminar repuesto',
            `¿Eliminar «${part.name}» del inventario? Las mantenciones históricas conservarán su registro.`,
            'Eliminar repuesto',
            { danger: true },
        );
        if (!ok) return;
        showError();
        try {
            await postJson('/api/spare-parts/manage/', { action: 'delete', id: part.id });
            document.dispatchEvent(new CustomEvent('spare-parts:changed'));
            await load();
        } catch (error) {
            showError(error.message);
        }
    }

    async function loadMovements(partId) {
        const box = byId('spareAdjustMovements');
        if (!box) return;
        const currentEpoch = ++movementsEpoch;
        box.textContent = 'Cargando movimientos…';
        try {
            const data = await request(`/api/spare-parts/${partId}/movements/`);
            if (currentEpoch !== movementsEpoch || adjustingPart?.id !== partId) return;
            if (data.part) {
                adjustingPart = data.part;
                byId('spareAdjustCurrent').textContent = `Stock actual: ${data.part.stock ?? 'Sin control'} · Límite: ${data.part.min_stock ?? 'Sin límite'}`;
            }
            const rows = data.movements || [];
            if (!rows.length) {
                box.textContent = 'Aún no hay movimientos registrados.';
                return;
            }
            const frag = document.createDocumentFragment();
            for (const row of rows) {
                const div = document.createElement('div');
                div.className = 'spare-movement-row';
                const sign = row.delta > 0 ? `+${row.delta}` : String(row.delta);
                const when = new Date(row.created_at).toLocaleString('es-CL');
                const title = document.createElement('div');
                title.innerHTML = '';
                const strong = document.createElement('strong');
                strong.textContent = `${row.type_label} (${sign})`;
                const stockSpan = document.createElement('span');
                stockSpan.className = 'text-secondary ms-1';
                stockSpan.textContent = row.stock_after === null ? '' : `→ Stock: ${row.stock_after}`;
                title.append(strong, stockSpan);

                const meta = document.createElement('div');
                meta.className = 'text-muted';
                meta.textContent = [when, row.actor, row.note].filter(Boolean).join(' · ');
                div.append(title, meta);
                frag.append(div);
            }
            box.replaceChildren(frag);
        } catch (error) {
            if (currentEpoch === movementsEpoch && adjustingPart?.id === partId) {
                box.textContent = error.message;
            }
        }
    }

    function openAdjustModal(part) {
        if (!adjustModal) return;
        adjustingPart = part;
        byId('spareAdjustError').textContent = '';
        byId('spareAdjustTitle').textContent = `Stock · ${part.name}`;
        byId('spareAdjustCurrent').textContent = `Stock actual: ${part.stock ?? 'Sin control'} · Límite: ${part.min_stock ?? 'Sin límite'}`;
        byId('spareAdjustMode').value = 'restock';
        byId('spareAdjustAmount').value = '1';
        byId('spareAdjustAmount').min = '1';
        byId('spareAdjustNote').value = '';
        adjustModal.show();
        loadMovements(part.id);
    }

    async function submitAdjust(event) {
        event.preventDefault();
        if (!adjustingPart) return;
        const errBox = byId('spareAdjustError');
        const btn = byId('btnSaveSpareAdjust');
        errBox.textContent = '';
        const mode = byId('spareAdjustMode').value;
        const amount = Number(byId('spareAdjustAmount').value);
        const note = byId('spareAdjustNote').value.trim();
        btn.disabled = true;
        try {
            await postJson(`/api/spare-parts/${adjustingPart.id}/adjust/`, { mode, amount, note });
            adjustModal.hide();
            document.dispatchEvent(new CustomEvent('spare-parts:changed'));
            await load();
        } catch (error) {
            errBox.textContent = error.message;
        } finally {
            btn.disabled = false;
        }
    }

    function open() {
        if (!appState.user) return;
        switchView(view);
        load();
    }

    btnOpen?.addEventListener('click', open);
    btnBack?.addEventListener('click', () => switchView(viewMainMenu));
    btnNew?.addEventListener('click', () => openFormModal(null));
    searchInput?.addEventListener('input', () => {
        clearTimeout(searchTimer);
        searchTimer = setTimeout(load, 200);
    });
    mandatoryFilter?.addEventListener('change', load);
    categoryFilter?.addEventListener('change', load);
    lowStockFilter?.addEventListener('change', load);

    byId('sparePartType')?.addEventListener('change', syncFormRules);
    byId('sparePartTrackStock')?.addEventListener('change', syncFormRules);
    byId('sparePartAlertEnabled')?.addEventListener('change', syncFormRules);
    formEl?.addEventListener('submit', submitForm);

    byId('spareAdjustMode')?.addEventListener('change', ({ target }) => {
        const amount = byId('spareAdjustAmount');
        amount.min = target.value === 'restock' ? '1' : '0';
        if (target.value === 'restock' && Number(amount.value) < 1) amount.value = '1';
    });
    adjustForm?.addEventListener('submit', submitAdjust);

    document.addEventListener('click', event => {
        const trigger = event.target.closest('[data-open-spare-inventory]');
        if (!trigger || !appState.user) return;
        event.preventDefault();
        const panel = document.getElementById('inboxPanel');
        if (panel?.open) {
            panel.close();
            history.replaceState(null, '', '/');
        }
        open();
    });

    function maybeOpenOnLogin() {
        if (!appState.user || !openOnLogin) return;
        openOnLogin = false;
        history.replaceState(null, '', '/');
        setTimeout(() => {
            if (appState.user) open();
        }, 0);
    }

    window.addEventListener('app-user-changed', maybeOpenOnLogin);
    maybeOpenOnLogin();

    window.sparePartsInventory = {
        open,
        reload: load,
        reset() {
            epoch++;
            movementsEpoch++;
            clearTimeout(searchTimer);
            parts = [];
            categories = [];
            canManage = false;
            editingPart = null;
            editingOriginalStock = null;
            editingOriginalTracking = false;
            adjustingPart = null;
            if (searchInput) searchInput.value = '';
            if (mandatoryFilter) mandatoryFilter.value = '';
            if (categoryFilter) categoryFilter.value = '';
            if (lowStockFilter) lowStockFilter.checked = false;
            formModal?.hide();
            adjustModal?.hide();
            listEl.replaceChildren();
            statusEl.textContent = '';
            showError();
        },
    };
})();
