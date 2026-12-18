/* Compact upward connection-signal meter (3 green, 2 yellow, 1 red, 0 black with red slash). */
(() => {
    let currentLevel = navigator.onLine ? 3 : 0;
    let lastLatencyMs = null;
    let probing = null;
    let lastReachableAt = 0;
    let consecutiveTimeouts = 0;
    const meters = [];

    const LABELS = {
        3: 'Señal excelente con la app',
        2: 'Señal media (conexión lenta)',
        1: 'Señal débil con la app',
        0: 'Sin conexión con la app',
    };

    function createMeterElement(extraClass = '') {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = `app-signal-meter${extraClass ? ' ' + extraClass : ''}`;
        button.dataset.signalMeter = '';
        button.dataset.level = String(currentLevel);
        button.setAttribute('aria-label', LABELS[currentLevel]);
        button.title = LABELS[currentLevel];
        button.innerHTML = `<svg width="18" height="16" viewBox="0 0 24 20" aria-hidden="true" focusable="false">
            <path class="sig-arc sig-arc-3" d="M 2.3 7.2 A 13.5 13.5 0 0 1 21.7 7.2" fill="none" stroke-width="2.2" stroke-linecap="round"/>
            <path class="sig-arc sig-arc-2" d="M 5.4 10.6 A 9.2 9.2 0 0 1 18.6 10.6" fill="none" stroke-width="2.2" stroke-linecap="round"/>
            <path class="sig-arc sig-arc-1" d="M 8.5 14 A 5 5 0 0 1 15.5 14" fill="none" stroke-width="2.2" stroke-linecap="round"/>
            <circle class="sig-dot" cx="12" cy="17.2" r="1.8"/>
            <line class="sig-slash" x1="4" y1="17.5" x2="20" y2="2.5" stroke-width="2.4" stroke-linecap="round"/>
        </svg>`;
        button.addEventListener('click', () => {
            probe().catch(() => {});
            window.relPWA?.open();
        });
        meters.push(button);
        return button;
    }

    function isSlow() {
        const effectiveType = navigator.connection?.effectiveType || '';
        const rtt = Number(navigator.connection?.rtt || 0);
        return currentLevel === 1 || currentLevel === 2
            || ['slow-2g', '2g', '3g'].includes(effectiveType)
            || (rtt >= 450);
    }

    function applyLevel(level, latencyMs = lastLatencyMs) {
        const previous = currentLevel;
        currentLevel = Math.max(0, Math.min(3, Number(level) || 0));
        lastLatencyMs = latencyMs;
        const suffix = latencyMs !== null && currentLevel > 0 ? ` (${latencyMs} ms)` : '';
        const text = `${LABELS[currentLevel]}${suffix}`;
        for (const button of meters) {
            button.dataset.level = String(currentLevel);
            button.setAttribute('aria-label', text);
            button.title = text;
        }
        if (currentLevel !== previous) {
            window.dispatchEvent(new CustomEvent('app-signal-changed', {
                detail: { level: currentLevel, previous, slow: isSlow() },
            }));
        }
    }

    function mountMeters() {
        const mainHeader = document.querySelector('#viewMainMenu .app-header');
        const userDropdown = mainHeader?.querySelector('.user-menu-dropdown');
        if (mainHeader && userDropdown && !mainHeader.querySelector('[data-signal-meter]')) {
            const group = document.createElement('div');
            group.className = 'app-header-actions';
            userDropdown.before(group);
            group.append(createMeterElement(), userDropdown);
        }

        for (const viewId of ['viewSavedMotors', 'viewImportAutoCAD', 'viewImportPDF']) {
            const header = document.querySelector(`#${viewId} .app-header`);
            if (header && !header.querySelector('[data-signal-meter]')) {
                header.append(createMeterElement());
            }
        }

        const fullscreenToolbar = document.querySelector('.plan-fullscreen-toolbar');
        const fullscreenMenuBtn = document.getElementById('btnPlanFullscreenMenu');
        if (fullscreenToolbar && fullscreenMenuBtn && !fullscreenToolbar.querySelector('[data-signal-meter]')) {
            fullscreenMenuBtn.before(createMeterElement('is-fullscreen'));
        }

        const loginView = document.getElementById('viewLogin');
        if (loginView && !loginView.querySelector('[data-signal-meter]')) {
            const bar = document.createElement('div');
            bar.className = 'login-signal-row';
            bar.append(createMeterElement());
            loginView.prepend(bar);
        }
    }

    function levelForLatency(rtt) {
        const effectiveType = navigator.connection?.effectiveType || '';
        if (rtt >= 1000 || ((effectiveType === 'slow-2g' || effectiveType === '2g') && rtt >= 700)) return 1;
        if (rtt >= 450 || (effectiveType === '3g' && rtt >= 300)) return 2;
        return 3;
    }

    function markReachable(latencyMs) {
        lastReachableAt = Date.now();
        consecutiveTimeouts = 0;
        if (typeof latencyMs === 'number' && Number.isFinite(latencyMs)) {
            applyLevel(levelForLatency(latencyMs), Math.round(latencyMs));
        } else if (currentLevel === 0) {
            applyLevel(3, lastLatencyMs);
        }
    }

    async function probe() {
        if (probing) return probing;
        probing = (async () => {
            if (!navigator.onLine) {
                consecutiveTimeouts = 0;
                applyLevel(0, null);
                return 0;
            }
            const controller = new AbortController();
            let timedOut = false;
            const timer = setTimeout(() => {
                timedOut = true;
                controller.abort();
            }, 10_000);
            const started = performance.now();
            try {
                const response = await fetch('/api/native/health/', {
                    method: 'GET',
                    cache: 'no-store',
                    credentials: 'same-origin',
                    signal: controller.signal,
                });
                const data = await response.json().catch(() => null);
                if (!response.ok || response.status >= 500 || data?.ok === false) {
                    consecutiveTimeouts = 0;
                    applyLevel(0, null);
                    return 0;
                }
                const measured = typeof data?.latency_ms === 'number' && Number.isFinite(data.latency_ms)
                    ? Math.max(0, Math.round(data.latency_ms))
                    : Math.round(performance.now() - started);
                const nextLevel = levelForLatency(measured);
                lastReachableAt = Date.now();
                consecutiveTimeouts = 0;
                applyLevel(nextLevel, measured);
                return nextLevel;
            } catch (_) {
                if (timedOut && navigator.onLine) {
                    consecutiveTimeouts += 1;
                    if (consecutiveTimeouts < 2 || (Date.now() - lastReachableAt) < 25_000) {
                        applyLevel(1, 10_000);
                        return 1;
                    }
                }
                consecutiveTimeouts = 0;
                applyLevel(0, null);
                return 0;
            } finally {
                clearTimeout(timer);
                probing = null;
            }
        })();
        return probing;
    }

    mountMeters();
    applyLevel(currentLevel, null);
    probe();

    window.addEventListener('online', () => probe());
    window.addEventListener('offline', () => {
        consecutiveTimeouts = 0;
        applyLevel(0, null);
    });
    window.addEventListener('app-server-reachable', (event) => {
        markReachable(event.detail?.latencyMs);
    });
    let lastOffline = Boolean(window.relOffline?.offline);
    window.addEventListener('pwa-state-changed', () => {
        const nextOffline = Boolean(window.relOffline?.offline);
        if (nextOffline === lastOffline) return;
        lastOffline = nextOffline;
        if (!navigator.onLine) {
            consecutiveTimeouts = 0;
            applyLevel(0, null);
        } else {
            probe();
        }
    });
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden) probe();
    });
    setInterval(() => {
        if (!document.hidden) probe();
    }, 15_000);

    window.appSignalMeter = {
        get level() { return currentLevel; },
        get latencyMs() { return lastLatencyMs; },
        isSlow,
        isOffline: () => currentLevel === 0 || !navigator.onLine,
        probe,
        applyLevel,
    };
})();
