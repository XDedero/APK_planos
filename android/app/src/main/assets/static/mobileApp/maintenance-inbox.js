(() => {
    const inbox = document.getElementById('maintenanceInbox');
    if (!inbox) return;
    const panel = document.getElementById('inboxPanel');
    const opener = document.querySelector('[data-open-inbox]');
    const body = inbox.querySelector('[data-inbox-body]');
    const error = inbox.querySelector('[data-inbox-error]');
    const status = inbox.querySelector('[data-inbox-status]');
    const syncIndicator = inbox.querySelector('[data-inbox-sync-indicator]');
    const retry = inbox.querySelector('[data-inbox-retry]');
    const back = inbox.querySelector('[data-inbox-back]');
    const adminLink = inbox.querySelector('[data-inbox-admin]');
    const returnUrl = location.href;
    const directUser = body?.firstElementChild?.dataset.user;
    const userId = () => typeof appState === 'undefined'
        ? document.documentElement.dataset.sessionUser || directUser || ''
        : String(appState.user?.id || '');
    const visible = () => !document.hidden && (!panel || panel.open);
    const plainClick = event => !event.defaultPrevented && event.button === 0 &&
        !event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey;
    let submitting = false;
    let pending = 0;
    let version = 0;
    let reading = null;
    let forceQueued = false;
    let lightboxOpener = null;
    let actionProgressTimer = null;
    let activeActionDisableTimer = null;
    let activeActionProgress = null;
    let activeActionForm = null;

    const lightbox = document.createElement('dialog');
    lightbox.className = 'evidence-lightbox';
    lightbox.dataset.evidenceLightbox = '';
    lightbox.setAttribute('aria-labelledby', 'evidenceLightboxTitle');
    lightbox.innerHTML = `
      <div class="evidence-lightbox-bar">
        <button type="button" class="btn btn-light btn-sm" data-evidence-close>← Volver</button>
        <span id="evidenceLightboxTitle" class="evidence-lightbox-title" data-evidence-caption></span>
        <button type="button" class="btn-close btn-close-white" data-evidence-close aria-label="Cerrar imagen" title="Cerrar imagen"></button>
      </div>
      <div class="evidence-lightbox-stage" data-evidence-stage>
        <p class="evidence-lightbox-status" data-evidence-status role="status" hidden></p>
        <img class="evidence-lightbox-img" data-evidence-img alt="">
      </div>`;
    inbox.append(lightbox);
    const lightboxTitle = lightbox.querySelector('[data-evidence-caption]');
    const lightboxStage = lightbox.querySelector('[data-evidence-stage]');
    const lightboxStatus = lightbox.querySelector('[data-evidence-status]');
    const lightboxImg = lightbox.querySelector('[data-evidence-img]');

    function openEvidenceLightbox(link) {
        lightboxOpener = link;
        const label = link.dataset.evidenceTitle || link.querySelector('img')?.alt || 'Imagen adjunta';
        lightboxTitle.textContent = label;
        lightboxImg.alt = label;
        lightboxImg.hidden = true;
        lightboxImg.removeAttribute('src');
        lightboxStatus.textContent = 'Cargando imagen…';
        lightboxStatus.hidden = false;
        lightboxImg.onload = () => {
            if (!lightbox.open) return;
            lightboxStatus.hidden = true;
            lightboxImg.hidden = false;
        };
        lightboxImg.onerror = () => {
            if (!lightbox.open) return;
            lightboxImg.hidden = true;
            lightboxStatus.textContent = 'No se pudo cargar la imagen.';
            lightboxStatus.hidden = false;
        };
        if (!lightbox.open) lightbox.showModal();
        lightboxImg.src = link.href;
    }

    lightbox.addEventListener('click', event => {
        if (event.target.closest('[data-evidence-close]') || event.target === lightbox || event.target === lightboxStage) {
            lightbox.close();
        }
    });
    lightbox.addEventListener('cancel', event => {
        event.stopPropagation();
    });
    lightbox.addEventListener('close', () => {
        lightboxImg.onload = null;
        lightboxImg.onerror = null;
        lightboxImg.hidden = true;
        lightboxImg.removeAttribute('src');
        lightboxStatus.hidden = true;
        lightboxStatus.textContent = '';
        if (lightboxOpener?.isConnected) lightboxOpener.focus();
        lightboxOpener = null;
    });

    inbox.addEventListener('click', event => {
        const link = event.target.closest('a[data-evidence-preview]');
        if (!link || !plainClick(event)) return;
        event.preventDefault();
        openEvidenceLightbox(link);
    });

    function showError(message = '') {
        if (!error) return;
        error.textContent = message;
        error.hidden = !message;
    }

    function showStatus(message = '', failed = false) {
        if (!status) return;
        status.textContent = message;
        status.hidden = !message;
        if (retry) retry.hidden = !failed;
    }

    function setSyncing(active) {
        if (syncIndicator) syncIndicator.hidden = !active;
    }

    function progressLabelFor(form, submitter) {
        if (submitter?.dataset?.actionProgressLabel) {
            return submitter.dataset.actionProgressLabel;
        }
        const repairDecision = form.elements?.repair_decision?.value || '';
        const maintenanceDecision = form.elements?.maintenance_decision?.value || '';
        if (repairDecision) {
            if (repairDecision === 'accept' && maintenanceDecision === 'accept') return 'Confirmando arreglo y mantención…';
            if (repairDecision === 'accept' && maintenanceDecision === 'reject') return 'Confirmando revisión del arreglo…';
            if (repairDecision === 'accept') return 'Confirmando arreglo…';
            if (repairDecision === 'reject' && maintenanceDecision === 'accept') return 'Confirmando revisión del arreglo…';
            if (repairDecision === 'reject') return 'Rechazando arreglo…';
        }
        return form.dataset.actionProgressLabel || 'Procesando…';
    }

    function clearActionProgress() {
        if (actionProgressTimer !== null) {
            window.clearInterval(actionProgressTimer);
            actionProgressTimer = null;
        }
        if (activeActionDisableTimer !== null) {
            window.clearTimeout(activeActionDisableTimer);
            activeActionDisableTimer = null;
        }
        if (activeActionProgress) {
            activeActionProgress.remove();
            activeActionProgress = null;
        }
        if (activeActionForm) {
            for (const btn of activeActionForm.querySelectorAll('button[type="submit"], [data-close-dialog]')) {
                btn.disabled = false;
                if (btn.dataset.originalLabel !== undefined) {
                    btn.textContent = btn.dataset.originalLabel;
                    delete btn.dataset.originalLabel;
                }
            }
            activeActionForm = null;
        }
    }

    function showActionProgress(form, submitter) {
        clearActionProgress();
        const bar = document.createElement('div');
        bar.className = 'inbox-action-progress';
        bar.dataset.actionProgress = '';
        bar.setAttribute('role', 'status');
        bar.setAttribute('aria-live', 'polite');

        const head = document.createElement('div');
        head.className = 'inbox-action-progress-head';

        const label = document.createElement('span');
        label.className = 'inbox-action-progress-label';
        label.textContent = progressLabelFor(form, submitter);

        const timer = document.createElement('span');
        timer.className = 'inbox-action-progress-timer';
        timer.textContent = '0,0 s';

        const track = document.createElement('div');
        track.className = 'inbox-action-progress-track';
        track.setAttribute('aria-hidden', 'true');

        const fill = document.createElement('span');
        fill.className = 'inbox-action-progress-fill';

        track.append(fill);
        head.append(label, timer);
        bar.append(head, track);
        form.append(bar);

        const startedAt = typeof performance !== 'undefined' && performance.now ? performance.now() : Date.now();
        const updateTimer = () => {
            const now = typeof performance !== 'undefined' && performance.now ? performance.now() : Date.now();
            const seconds = Math.max(0, (now - startedAt) / 1000);
            timer.textContent = `${seconds.toFixed(1).replace('.', ',')} s`;
        };
        actionProgressTimer = window.setInterval(updateTimer, 100);
        activeActionProgress = bar;
        activeActionForm = form;
        activeActionDisableTimer = window.setTimeout(() => {
            activeActionDisableTimer = null;
            for (const btn of form.querySelectorAll('button[type="submit"], [data-close-dialog]')) {
                btn.disabled = true;
            }
        }, 0);
    }

    function prepareDevice() {
        document.dispatchEvent(new CustomEvent('inbox-device-ready', {
            detail: inbox.querySelector('#deviceNotifications'),
        }));
    }

    function writing() {
        return Boolean(inbox.querySelector('dialog[open], details[open]')) || Array.from(body.querySelectorAll(
            '[data-maintenance-submit] input:not([type="hidden"]), [data-maintenance-submit] textarea'
        )).some(field => field.value);
    }

    function applyDismissed(root) {
        const dismissed = window.__planosInboxDismissed;
        if (!dismissed?.size || !root) return;
        for (const card of root.querySelectorAll('article[data-notice-id]')) {
            if (dismissed.has(String(card.dataset.noticeId))) card.remove();
        }
        const list = root.querySelector('#inboxList');
        if (list) {
            const hasVisible = Boolean(list.querySelector('article.management-card:not([hidden])') || root.querySelector('[data-review-item]'));
            const empty = list.querySelector('[data-inbox-empty]');
            if (empty) {
                empty.hidden = hasVisible;
            } else if (!hasVisible) {
                const placeholder = document.createElement('p');
                placeholder.className = 'management-card mb-0';
                placeholder.dataset.inboxEmpty = 'true';
                placeholder.textContent = 'Aún no tienes notificaciones.';
                list.append(placeholder);
            }
        }
    }

    function applyContentNode(next, user) {
        if (!next || (user && next.dataset.user && next.dataset.user !== user)) return false;
        applyDismissed(next);
        const focused = document.activeElement?.closest?.('[data-inbox-dismiss], [data-dismiss-form]');
        const focusedAction = focused?.action || '';
        const content = body.firstElementChild;
        if (content) {
            content.replaceWith(next);
        } else {
            body.append(next);
        }
        if (focusedAction) {
            const replacement = Array.from(next.querySelectorAll('[data-inbox-dismiss], [data-dismiss-form]'))
                .find(form => form.action === focusedAction);
            (replacement?.querySelector('button') || inbox.querySelector('nav a'))?.focus();
        }
        if (adminLink) adminLink.hidden = next.dataset.canReply !== 'true';
        if (visible()) prepareDevice();
        showStatus();
        document.dispatchEvent(new CustomEvent('inbox-content-updated'));
        return true;
    }

    function isColdContent(node) {
        if (!node) return true;
        if (node.dataset?.cached === '0') return true;
        if (node.dataset?.cached === '1') return false;
        return Boolean(node.querySelector?.('[data-inbox-empty]')?.textContent?.includes('Cargando notificaciones'));
    }

    function setEmptyPlaceholder(node, text) {
        const empty = node?.querySelector?.('[data-inbox-empty]');
        if (empty && empty.textContent?.includes('Cargando notificaciones')) {
            empty.textContent = text;
        }
    }

    async function refreshInbox({ preload = false, force = false, ignoreWriting = false } = {}) {
        const user = userId();
        if (!user || pending || submitting || (!preload && !visible()) || (!ignoreWriting && writing())) return;
        if (reading) {
            if (force) forceQueued = true;
            return;
        }
        let content = body.firstElementChild;
        const request = reading = new AbortController();
        const originalVersion = version;
        const current = () => version === originalVersion && userId() === user;
        const options = { cache: 'no-store', credentials: 'same-origin', signal: request.signal };
        if (!content || isColdContent(content)) showStatus('Cargando notificaciones…');
        setSyncing(true);
        try {
            if (!content || force) {
                const url = new URL(panel && opener ? opener.href : location.href, location.origin);
                url.searchParams.set('partial', '1');
                const response = await fetch(url, options);
                if (!response.ok || response.redirected) throw new Error('No se pudo cargar el buzón.');
                const template = document.createElement('template');
                template.innerHTML = await response.text();
                const next = template.content.querySelector('[data-inbox-content]');
                if (!current() || submitting || (!ignoreWriting && writing())) return;
                if (!applyContentNode(next, user)) throw new Error('No se pudo cargar el buzón.');
                content = body.firstElementChild;
                if (isColdContent(content)) showStatus('Cargando notificaciones del servidor…');
            }
            const syncBase = inbox.dataset.syncUrl;
            if (syncBase) {
                const syncUrl = new URL(syncBase, location.origin);
                syncUrl.searchParams.set('revision', content?.dataset.revision || '');
                const syncResponse = await fetch(syncUrl, options);
                const syncData = await syncResponse.json().catch(() => null);
                if (!current() || submitting || (!ignoreWriting && writing())) return;
                if (!syncResponse.ok || !syncData) {
                    const message = syncData?.error || 'No se pudo cargar el buzón.';
                    setEmptyPlaceholder(content, message);
                    showStatus(message, true);
                    return;
                }
                if (syncData.offline || syncData.error) {
                    const cold = isColdContent(content);
                    const message = syncData.error || (cold
                        ? 'Sin conexión para cargar las notificaciones.'
                        : 'Sin conexión: mostrando notificaciones guardadas.');
                    if (cold) setEmptyPlaceholder(content, 'No se pudo conectar con la nube.');
                    showStatus(message, true);
                    return;
                }
                if (syncData.changed && syncData.html) {
                    const template = document.createElement('template');
                    template.innerHTML = syncData.html;
                    const syncedNode = template.content.querySelector('[data-inbox-content]');
                    if (syncedNode) {
                        if (typeof syncData.revision === 'string') syncedNode.dataset.revision = syncData.revision;
                        if (syncedNode.dataset) syncedNode.dataset.cached = '1';
                        applyContentNode(syncedNode, user);
                    }
                } else {
                    if (content?.dataset) {
                        if (typeof syncData.revision === 'string') content.dataset.revision = syncData.revision;
                        content.dataset.cached = '1';
                    }
                    setEmptyPlaceholder(content, 'Aún no tienes notificaciones.');
                    showStatus();
                }
            } else if (content && !force && inbox.dataset.changesUrl && navigator.onLine) {
                const changesUrl = new URL(inbox.dataset.changesUrl, location.origin);
                changesUrl.searchParams.set('revision', content.dataset.revision || '');
                const check = await fetch(changesUrl, options);
                if (check.ok && (await check.json()).changed && current() && (ignoreWriting || !writing())) {
                    const url = new URL(panel && opener ? opener.href : location.href, location.origin);
                    url.searchParams.set('partial', '1');
                    const response = await fetch(url, options);
                    if (response.ok && !response.redirected) {
                        const template = document.createElement('template');
                        template.innerHTML = await response.text();
                        const next = template.content.querySelector('[data-inbox-content]');
                        if (current() && !submitting && (ignoreWriting || !writing())) applyContentNode(next, user);
                    }
                }
            }
        } catch (err) {
            if (request.signal.aborted) return;
            if (current()) {
                const message = err?.message && err.message !== 'Failed to fetch'
                    ? err.message
                    : 'No se pudo cargar el buzón.';
                setEmptyPlaceholder(content, 'No se pudo cargar el buzón.');
                showStatus(message, true);
            }
        } finally {
            if (reading === request) {
                reading = null;
                setSyncing(false);
            }
            if (forceQueued) {
                forceQueued = false;
                if (visible() && !pending && !submitting && !writing()) {
                    refreshInbox({ force: true });
                }
            }
        }
    }

    async function dismiss(form) {
        const item = form.closest('article[data-notice-id], [data-inbox-item]');
        const list = item?.parentElement;
        if (!item || !list) return;
        const emptyMessage = list.querySelector('[data-inbox-empty]');
        const firstVisible = () => list.querySelector('article[data-notice-id]:not([hidden]), [data-inbox-item]:not([hidden])');
        const hasVisibleItems = () => Boolean(firstVisible() || body.querySelector('[data-review-item]'));
        showError();
        pending += 1;
        version += 1;
        reading?.abort();
        const wasFocused = item.contains(document.activeElement);
        item.hidden = true;
        if (emptyMessage) emptyMessage.hidden = hasVisibleItems();
        if (wasFocused) {
            (list.querySelector('article:not([hidden]) button, [data-inbox-item]:not([hidden]) button') ||
                inbox.querySelector('nav a'))?.focus();
        }
        try {
            const response = await fetch(form.action, {
                method: 'POST', credentials: 'same-origin', cache: 'no-store', keepalive: true,
                redirect: 'error', headers: {
                    'Accept': 'application/json',
                    'X-CSRFToken': form.elements.csrfmiddlewaretoken?.value || '',
                },
            });
            if (response.status !== 204 && response.status !== 200 && response.status !== 404) throw new Error();
            item.remove();
        } catch {
            item.hidden = false;
            if (item.isConnected) showError('No se pudo eliminar la notificación. Puedes volver a intentarlo.');
        } finally {
            pending -= 1;
            if (emptyMessage) emptyMessage.hidden = hasVisibleItems();
            if (!firstVisible() && item.parentElement !== list && list.isConnected &&
                    inbox.querySelector('[data-inbox-pages]')) refreshInbox({ force: true });
        }
    }

    inbox.addEventListener('submit', event => {
        if (event.defaultPrevented || event.target.method === 'dialog') return;
        const form = event.target;
        if (form.matches('[data-inbox-dismiss], [data-dismiss-form]')) {
            event.preventDefault();
            if (!submitting && !form.closest('article[data-notice-id], [data-inbox-item]')?.hidden) dismiss(form);
        } else if (submitting) {
            event.preventDefault();
        } else {
            submitting = true;
            if (form.matches('[data-maintenance-submit]') && event.submitter) {
                if (event.submitter.dataset.originalLabel === undefined) {
                    event.submitter.dataset.originalLabel = event.submitter.textContent;
                }
                event.submitter.textContent = 'Enviando…';
            }
            if (form.matches('[data-action-progress-form]')) {
                showActionProgress(form, event.submitter);
            }
        }
    });
    inbox.addEventListener('change', ({ target }) => {
        if (!target.matches('[data-maintenance-submit] input[type="file"]')) return;
        const files = Array.from(target.files);
        target.setCustomValidity(files.length > 3 ? 'Puedes adjuntar hasta 3 imágenes.'
            : files.some(file => file.size > 25 * 1024 * 1024) ? 'Cada imagen debe pesar hasta 25 MB.' : '');
        target.reportValidity();
    });

    function resetInbox() {
        if (lightbox.open) lightbox.close();
        clearActionProgress();
        version += 1;
        forceQueued = false;
        reading?.abort();
        reading = null;
        setSyncing(false);
        submitting = false;
        body.replaceChildren();
        if (!panel) {
            location.replace(inbox.querySelector('nav a').href);
            return;
        }
        if (adminLink) adminLink.hidden = true;
        showStatus();
        showError();
        if (panel.open) {
            panel.close();
            history.replaceState(null, '', returnUrl);
        }
    }

    if (panel && opener) {
        const showPanel = () => {
            if (!panel.open) panel.showModal();
            prepareDevice();
            refreshInbox({ force: true });
        };
        opener.addEventListener('click', event => {
            if (!plainClick(event) || !userId()) return;
            event.preventDefault();
            history.pushState({ notificationInbox: true }, '', opener.href);
            showPanel();
        });
        const preload = () => {
            if (!body.firstElementChild && !panel.open) refreshInbox({ preload: true });
        };
        opener.addEventListener('pointerenter', preload);
        opener.addEventListener('focus', preload);
        back?.addEventListener('click', event => {
            if (!plainClick(event)) return;
            event.preventDefault();
            history.back();
        });
        panel.addEventListener('cancel', event => {
            event.preventDefault();
            history.back();
        });
        panel.addEventListener('close', () => {
            if (history.state?.notificationInbox) history.back();
        });
        window.addEventListener('popstate', () => {
            if (history.state?.notificationInbox && userId()) {
                if (!panel.open) showPanel();
            } else if (panel.open) panel.close();
        });
        retry?.addEventListener('click', () => refreshInbox({ force: true }));
        window.addEventListener('app-user-changed', resetInbox);
    } else {
        prepareDevice();
        refreshInbox();
    }

    document.addEventListener('planos-inbox-submit-start', () => {
        submitting = true;
        version += 1;
        forceQueued = false;
        reading?.abort();
        reading = null;
        setSyncing(false);
    });
    document.addEventListener('planos-inbox-refresh', event => {
        submitting = false;
        clearActionProgress();
        for (const dialog of body.querySelectorAll('dialog[open]')) dialog.close();
        for (const details of body.querySelectorAll('details[open]')) details.open = false;
        const detail = event?.detail;
        if (detail && typeof detail.html === 'string' && detail.html) {
            version += 1;
            forceQueued = false;
            reading?.abort();
            reading = null;
            const user = userId();
            const template = document.createElement('template');
            template.innerHTML = detail.html;
            const next = template.content.querySelector('[data-inbox-content]');
            if (next) {
                if (typeof detail.revision === 'string') next.dataset.revision = detail.revision;
                if (next.dataset) next.dataset.cached = '1';
                if (applyContentNode(next, user)) {
                    showError();
                    showStatus();
                    return;
                }
            }
        }
        refreshInbox({ force: true, ignoreWriting: true });
    });
    document.addEventListener('planos-inbox-submit-error', () => {
        submitting = false;
        clearActionProgress();
    });
    const channel = window.appStartupSession?.channel ||
        (typeof BroadcastChannel === 'function' ? new BroadcastChannel('planos-auth-session') : null);
    channel?.addEventListener('message', resetInbox);
    window.addEventListener('storage', event => {
        if (event.key === 'planos.auth.change') resetInbox();
    });
    window.addEventListener('pageshow', event => {
        if (!event.persisted) return;
        submitting = false;
        clearActionProgress();
        refreshInbox();
    });
    document.addEventListener('visibilitychange', refreshInbox);
    window.addEventListener('online', refreshInbox);
    window.setInterval(refreshInbox, 4000);
})();
