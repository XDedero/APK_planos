/* Automatically keep opened drawings synchronized with the cloud version. */
(() => {
    const key = plan => `plan.version.${appState.user?.id}.${plan.kind}.${plan.cloud_key || plan.id}`;
    function remembered(plan) { try { return localStorage.getItem(key(plan)); } catch (_) { return null; } }
    function remember(plan) {
        try {
            if (plan?.project_version) localStorage.setItem(key(plan), plan.project_version);
            localStorage.removeItem(key(plan) + '.stale');
        } catch (_) {}
    }
    async function request(url, post = false) {
        const response = await fetch(url, {
            credentials: 'same-origin',
            cache: 'no-store',
            ...(post ? { method: 'POST', headers: { 'X-CSRFToken': csrfToken() } } : {}),
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) {
            if (response.status === 401) window.appAuth?.expire();
            throw new Error(data.error || 'No se pudo comprobar o actualizar el plano.');
        }
        return data;
    }
    async function beforeOpen(plan) {
        if (!plan || !plan.version_url || !navigator.onLine || window.relOffline?.offline) return plan;
        const user = appState.user?.id;
        const slowNow = Boolean(window.appSignalMeter?.isSlow?.());
        const workspace = window.projectWorkspace;
        let bannerShown = false;
        const showBanner = () => {
            if (!bannerShown) {
                bannerShown = true;
                workspace?.showSlowCloudSync?.('Señal lenta: cargando plano de la nube…');
            }
        };
        if (slowNow) showBanner();
        const slowTimer = slowNow ? null : setTimeout(showBanner, 600);
        let updatedFromCloud = false;
        try {
            const current = plan.project_version || '';
            const cached = remembered(plan) || '';
            const known = current || cached;
            const url = new URL(plan.version_url, location.href);
            url.searchParams.set('version', known);
            url.searchParams.set('live', '1');
            const result = await request(url);
            if (appState.user?.id !== user) return null;
            if (result.has_conflict) {
                workspace?.showPlanConflict?.(plan, result);
                plan.auto_save = true;
                remember(plan);
                return plan;
            }
            const localRev = plan._liveRevision || plan.live_revision || '';
            const liveChanged = Boolean(result.live_revision && (!localRev || result.live_revision !== localRev));
            const versionChanged = Boolean(result.stale || result.remote || (current && result.latest_version && result.latest_version !== current));
            if (versionChanged || liveChanged) {
                if (window.appSignalMeter?.isSlow?.()) showBanner();
                const target = result.remote ? result.refresh_url : (plan.published_detail_url || plan.detail_url);
                const data = await request(target, Boolean(result.remote));
                if (appState.user?.id !== user) return null;
                const fresh = data.plan || data;
                fresh.auto_save = true;
                if (plan._localSourceFile && !fresh._localSourceFile) fresh._localSourceFile = plan._localSourceFile;
                remember(fresh);
                workspace?.keepOnDevice?.(fresh, fresh._localSourceFile);
                if (result.remote) workspace?.listSaved?.({ quiet: true });
                if (data.warning) workspace?.checkPlanConflicts?.(fresh);
                updatedFromCloud = true;
                return fresh;
            }
            plan.auto_save = true;
            remember(plan);
            return plan;
        } catch (_) {
            if (plan) {
                plan.auto_save = true;
                remember(plan);
            }
            return plan;
        } finally {
            clearTimeout(slowTimer);
            if (bannerShown) {
                workspace?.hideSlowCloudSync?.(updatedFromCloud ? 'Plano actualizado desde la nube.' : '');
            }
        }
    }
    window.planVersions = { beforeOpen, remember, reset() {} };
})();
