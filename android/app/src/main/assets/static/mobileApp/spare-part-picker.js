/* Delegated spare parts picker inside maintenance and defect repair forms. */
(() => {
    const pickerStates = new WeakMap();
    const searchTimers = new WeakMap();

    function getState(picker) {
        let state = pickerStates.get(picker);
        if (!state) {
            state = {
                selected: new Map(),
                parts: [],
                loaded: false,
                loading: false,
                error: '',
                epoch: 0,
            };
            pickerStates.set(picker, state);
        }
        return state;
    }

    function syncHiddenInput(picker, state) {
        const hidden = picker.querySelector('[data-picker-input]');
        if (!hidden) return;
        const payload = [];
        const meta = [];
        for (const [id, entry] of state.selected.entries()) {
            if (entry.part.stock !== null && entry.part.stock <= 0) continue;
            if (entry.qtyInput?.isConnected) {
                const raw = parseInt(entry.qtyInput.value, 10);
                if (Number.isFinite(raw) && raw >= 1) {
                    entry.quantity = entry.part.stock !== null ? Math.min(raw, entry.part.stock) : raw;
                }
            }
            payload.push({ spare_part_id: Number(id), quantity: entry.quantity });
            meta.push({
                spare_part_id: Number(id),
                quantity: entry.quantity,
                name: entry.part.name || '',
                code: entry.part.code || '',
                category_name: entry.part.category_name || '',
                is_mandatory: Boolean(entry.part.is_mandatory),
                stock: entry.part.stock === undefined ? null : entry.part.stock,
            });
        }
        hidden.value = JSON.stringify(payload);
        hidden.dataset.selectedMeta = JSON.stringify(meta);
    }

    function stockLabel(part) {
        if (part.stock === null) return part.is_mandatory ? 'Stock: 0' : 'Sin control de stock';
        if (part.stock === 0) return 'Sin stock (0)';
        return `Disp: ${part.stock}`;
    }

    function renderSelected(picker, state) {
        const box = picker.querySelector('[data-picker-selected]');
        if (!box) return;
        box.replaceChildren();
        if (!state.selected.size) {
            box.hidden = true;
            syncHiddenInput(picker, state);
            return;
        }
        box.hidden = false;
        const frag = document.createDocumentFragment();
        for (const [id, entry] of state.selected.entries()) {
            const { part, quantity } = entry;
            const row = document.createElement('div');
            row.className = 'spare-picker-selected-row';

            const info = document.createElement('div');
            const name = document.createElement('div');
            name.className = 'fw-semibold';
            name.textContent = part.name;
            const meta = document.createElement('div');
            meta.className = 'small text-muted';
            meta.textContent = [
                part.is_mandatory ? 'Obligatorio' : 'No obligatorio',
                part.category_name || 'Sin categoría',
                stockLabel(part),
            ].join(' · ');
            info.append(name, meta);

            const qtyInput = document.createElement('input');
            qtyInput.type = 'number';
            qtyInput.className = 'form-control form-control-sm spare-picker-qty';
            qtyInput.min = '1';
            if (part.stock !== null) qtyInput.max = String(Math.max(1, part.stock));
            qtyInput.value = String(quantity);
            qtyInput.setAttribute('aria-label', `Cantidad de ${part.name}`);
            entry.qtyInput = qtyInput;
            qtyInput.addEventListener('input', () => {
                const raw = parseInt(qtyInput.value, 10);
                if (!Number.isFinite(raw) || raw < 1) return;
                entry.quantity = part.stock !== null ? Math.min(raw, Math.max(1, part.stock)) : raw;
                syncHiddenInput(picker, state);
                renderOptions(picker, state);
            });
            qtyInput.addEventListener('change', () => {
                let next = parseInt(qtyInput.value, 10);
                if (!Number.isFinite(next) || next < 1) next = 1;
                if (part.stock !== null && next > part.stock) next = Math.max(1, part.stock);
                qtyInput.value = String(next);
                entry.quantity = next;
                syncHiddenInput(picker, state);
                renderOptions(picker, state);
            });

            const removeBtn = document.createElement('button');
            removeBtn.type = 'button';
            removeBtn.className = 'btn btn-outline-danger btn-sm';
            removeBtn.textContent = '×';
            removeBtn.setAttribute('aria-label', `Quitar ${part.name}`);
            removeBtn.addEventListener('click', () => {
                state.selected.delete(id);
                renderSelected(picker, state);
                renderOptions(picker, state);
            });

            row.append(info, qtyInput, removeBtn);
            frag.append(row);
        }
        box.append(frag);
        syncHiddenInput(picker, state);
    }

    function renderOptions(picker, state) {
        const container = picker.querySelector('[data-picker-options]');
        const status = picker.querySelector('[data-picker-status]');
        if (!container || !status) return;

        if (state.loading && !state.loaded) {
            container.hidden = true;
            status.textContent = 'Cargando repuestos…';
            status.hidden = false;
            return;
        }
        if (state.error) {
            container.hidden = true;
            status.textContent = state.error;
            status.hidden = false;
            return;
        }
        if (!state.parts.length) {
            container.hidden = true;
            status.textContent = 'No hay repuestos que coincidan con la búsqueda.';
            status.hidden = false;
            return;
        }
        status.hidden = true;
        container.hidden = false;
        container.replaceChildren();

        const catName = picker.dataset.categoryName || '';
        const preferred = state.parts.filter(p => p.category_match);
        const others = state.parts.filter(p => !p.category_match);

        const appendGroup = (labelText, rows, isPreferredGroup) => {
            if (!rows.length) return;
            const heading = document.createElement('div');
            heading.className = 'spare-picker-group-label';
            heading.textContent = labelText;
            container.append(heading);

            for (const part of rows) {
                const btn = document.createElement('button');
                btn.type = 'button';
                btn.className = 'spare-picker-option' + (isPreferredGroup ? ' is-preferred' : '');
                btn.dataset.pickerAddId = String(part.id);

                const existing = state.selected.get(String(part.id));
                const depleted = part.stock !== null && part.stock <= 0;
                const maxed = part.stock !== null && existing && existing.quantity >= part.stock;
                if (depleted || maxed) btn.disabled = true;

                const left = document.createElement('span');
                left.className = 'text-truncate';
                left.textContent = part.code ? `${part.name} (${part.code})` : part.name;

                const right = document.createElement('span');
                right.className = 'small text-nowrap ' + (depleted ? 'text-danger' : 'text-secondary');
                const tag = [
                    part.category_name && !isPreferredGroup ? part.category_name : '',
                    stockLabel(part),
                    existing ? `✓ ×${existing.quantity}` : '',
                ].filter(Boolean).join(' · ');
                right.textContent = tag;

                btn.append(left, right);
                container.append(btn);
            }
        };

        if (preferred.length) {
            appendGroup(catName ? `Sugeridos para ${catName}` : 'De esta categoría', preferred, true);
            appendGroup('Otros repuestos', others, false);
        } else {
            appendGroup('Repuestos disponibles', state.parts, false);
        }
    }

    async function loadParts(picker, { force = false } = {}) {
        const state = getState(picker);
        const search = picker.querySelector('[data-picker-search]');
        const query = search ? search.value.trim() : '';
        if (state.loading && !force) return;
        const requestEpoch = ++state.epoch;
        state.loading = true;
        state.error = '';
        renderOptions(picker, state);
        try {
            const url = new URL('/api/spare-parts/', location.origin);
            if (picker.dataset.categoryId) url.searchParams.set('category_id', picker.dataset.categoryId);
            if (query) url.searchParams.set('q', query);
            const response = await fetch(url.toString(), { credentials: 'same-origin', cache: 'no-store' });
            const data = await response.json().catch(() => ({}));
            if (requestEpoch !== state.epoch) return;
            if (!response.ok) throw new Error(data.error || 'No se pudo cargar el inventario de repuestos.');
            state.parts = data.parts || [];
            const byId = new Map(state.parts.map(p => [String(p.id), p]));
            let selectedChanged = false;
            for (const [id, entry] of [...state.selected.entries()]) {
                const fresh = byId.get(id);
                if (fresh) {
                    entry.part = fresh;
                    if (fresh.stock !== null && fresh.stock <= 0) {
                        state.selected.delete(id);
                    } else if (fresh.stock !== null && entry.quantity > fresh.stock) {
                        entry.quantity = fresh.stock;
                    }
                    selectedChanged = true;
                } else if (!query) {
                    state.selected.delete(id);
                    selectedChanged = true;
                }
            }
            state.loaded = true;
            if (selectedChanged) renderSelected(picker, state);
        } catch (error) {
            if (requestEpoch !== state.epoch) return;
            state.error = error.message || 'Sin conexión para cargar repuestos.';
        } finally {
            if (requestEpoch === state.epoch) {
                state.loading = false;
                renderOptions(picker, state);
            }
        }
    }

    function addPart(picker, partId) {
        const state = getState(picker);
        const part = state.parts.find(p => String(p.id) === String(partId));
        if (!part) return;
        if (part.stock !== null && part.stock <= 0) return;
        const key = String(part.id);
        const existing = state.selected.get(key);
        if (existing) {
            if (part.stock !== null && existing.quantity >= part.stock) return;
            existing.quantity += 1;
        } else {
            state.selected.set(key, { part, quantity: 1 });
        }
        renderSelected(picker, state);
        renderOptions(picker, state);
    }

    document.addEventListener('toggle', event => {
        const details = event.target;
        if (!details.matches?.('details') || !details.open) return;
        for (const picker of details.querySelectorAll('[data-spare-part-picker]')) {
            const state = getState(picker);
            if (!state.loaded) loadParts(picker);
        }
    }, true);

    document.addEventListener('click', event => {
        const opener = event.target.closest('[data-open-dialog]');
        if (opener) {
            const dialog = document.getElementById(opener.dataset.openDialog);
            if (dialog) {
                for (const picker of dialog.querySelectorAll('[data-spare-part-picker]')) {
                    const state = getState(picker);
                    if (!state.loaded) loadParts(picker);
                }
            }
            return;
        }
        const refreshBtn = event.target.closest('[data-picker-refresh]');
        if (refreshBtn) {
            const picker = refreshBtn.closest('[data-spare-part-picker]');
            if (picker) loadParts(picker, { force: true });
            return;
        }
        const addBtn = event.target.closest('[data-picker-add-id]');
        if (addBtn) {
            const picker = addBtn.closest('[data-spare-part-picker]');
            if (picker) addPart(picker, addBtn.dataset.pickerAddId);
        }
    });

    document.addEventListener('input', event => {
        const search = event.target.closest('[data-picker-search]');
        if (!search) return;
        const picker = search.closest('[data-spare-part-picker]');
        if (!picker) return;
        clearTimeout(searchTimers.get(picker));
        searchTimers.set(picker, setTimeout(() => loadParts(picker, { force: true }), 180));
    });

    document.addEventListener('keydown', event => {
        if (event.key !== 'Enter') return;
        const search = event.target.closest('[data-picker-search]');
        if (!search) return;
        event.preventDefault();
        const picker = search.closest('[data-spare-part-picker]');
        if (picker) loadParts(picker, { force: true });
    });

    document.addEventListener('focusin', event => {
        const search = event.target.closest('[data-picker-search]');
        if (!search) return;
        const picker = search.closest('[data-spare-part-picker]');
        if (!picker) return;
        const state = getState(picker);
        if (!state.loaded && !state.loading) loadParts(picker);
    });

    document.addEventListener('submit', event => {
        const form = event.target;
        if (!form?.querySelectorAll) return;
        for (const picker of form.querySelectorAll('[data-spare-part-picker]')) {
            syncHiddenInput(picker, getState(picker));
        }
    }, true);

    document.addEventListener('spare-parts:changed', () => {
        for (const picker of document.querySelectorAll('[data-spare-part-picker]')) {
            const state = getState(picker);
            if (state.loaded) loadParts(picker, { force: true });
        }
    });

    document.addEventListener('spare-parts:restore', event => {
        const picker = event.target?.closest?.('[data-spare-part-picker]');
        if (!picker || !Array.isArray(event.detail)) return;
        const state = getState(picker);
        state.selected.clear();
        for (const item of event.detail) {
            const id = String(item?.spare_part_id ?? item?.id ?? '');
            const qty = parseInt(item?.quantity, 10);
            if (!id || !Number.isFinite(qty) || qty < 1) continue;
            const known = state.parts.find(p => String(p.id) === id);
            const part = known || {
                id: Number(id),
                name: String(item.name || `Repuesto #${id}`),
                code: String(item.code || ''),
                category_name: String(item.category_name || ''),
                is_mandatory: Boolean(item.is_mandatory),
                stock: item.stock === undefined ? null : item.stock,
            };
            state.selected.set(id, { part, quantity: qty });
        }
        renderSelected(picker, state);
        if (state.loaded) renderOptions(picker, state);
    });
})();
