(() => {
  function bindDeviceNotifications(notifications) {
    if (!notifications || notifications.dataset.nativeBound === '1') return;
    notifications.dataset.nativeBound = '1';
    const button = notifications.querySelector('button');
    const status = notifications.querySelector('[role="status"]');
    if (!button || !status) return;
    let active, busy = false, refreshPending = false;

    async function update(action) {
      if (busy) {
        if (action === 'state') refreshPending = true;
        return;
      }
      busy = true;
      button.disabled = true;
      if (action !== 'state') status.textContent = 'Guardando…';
      try {
        const state = await window.planosNative.bridge('notifications', { action });
        active = state.active;
        button.textContent = active ? 'Desactivar notificaciones' : 'Activar notificaciones en este dispositivo';
        if (active) status.textContent = 'Notificaciones activadas en este dispositivo.';
        else if (state.blocked) status.textContent = 'Permite las notificaciones en los ajustes de Android.';
        else if (action === 'disable') status.textContent = 'Notificaciones desactivadas en este dispositivo.';
        else if (action === 'enable') status.textContent = 'Acepta el permiso de Android para recibir avisos.';
        else status.textContent = 'Recibe avisos aunque la app esté cerrada.';
      } catch (error) {
        status.textContent = error.message;
      } finally {
        busy = false;
        if (refreshPending) {
          refreshPending = false;
          update('state');
        } else button.disabled = false;
      }
    }

    button.addEventListener('click', () => update(active === undefined ? 'state' : active ? 'disable' : 'enable'));
    window.addEventListener('planos-notifications-resume', () => update('state'));
    window.addEventListener('pageshow', event => { if (event.persisted) update('state'); });
    update('state');
  }

  bindDeviceNotifications(document.getElementById('deviceNotifications'));
  document.addEventListener('inbox-device-ready', event => {
    bindDeviceNotifications(event.detail || document.getElementById('deviceNotifications'));
  });
  document.addEventListener('submit', async event => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || form.method.toLowerCase() !== 'post' || form.id === 'loginForm') return;
    const pathname = new URL(form.action, location.origin).pathname;
    if (!/\/notificaciones\/|\/desperfectos\/historial\/|\/mi-cuenta\/contrasena\//.test(pathname)) return;
    const dismissMatch = pathname.match(/\/notificaciones\/(\d+)\/eliminar\/?$/);
    const isDismiss = form.hasAttribute('data-dismiss-form') || !!dismissMatch;
    event.preventDefault();
    if (isDismiss) event.stopPropagation();
    if (form.dataset.sending) return;
    form.dataset.sending = 'true';
    const body = new FormData(form, event.submitter);
    if (event.submitter?.name && !body.has(event.submitter.name)) {
      body.append(event.submitter.name, event.submitter.value || '');
    }
    const originalLabels = new Map();
    for (const button of form.querySelectorAll('button[type="submit"]')) {
      originalLabels.set(button, button.textContent);
    }
    const status = document.createElement('p');
    status.className = 'text-danger small mb-0 mt-2';
    status.setAttribute('role', 'alert');
    status.dataset.nativeStatus = 'true';
    const noticeId = form.dataset.noticeId || (dismissMatch ? dismissMatch[1] : '');
    const card = isDismiss ? form.closest('article.management-card') : null;
    const list = card ? card.parentElement : null;
    const nextSibling = card ? card.nextSibling : null;
    const dismissed = window.__planosInboxDismissed || (window.__planosInboxDismissed = new Set());
    if (isDismiss) {
      (card || form).querySelector('[data-native-status]')?.remove();
      if (noticeId) dismissed.add(String(noticeId));
      if (card && list) {
        card.remove();
        const hasVisible = Boolean(
          list.querySelector('article.management-card:not([hidden])')
          || document.getElementById('maintenanceInbox')?.querySelector('[data-review-item]'),
        );
        const existingEmpty = list.querySelector('[data-inbox-empty]');
        if (existingEmpty) {
          existingEmpty.hidden = hasVisible;
        } else if (!hasVisible) {
          const empty = document.createElement('p');
          empty.className = 'management-card mb-0';
          empty.dataset.inboxEmpty = 'true';
          empty.dataset.nativeCreated = '1';
          empty.textContent = 'Aún no tienes notificaciones.';
          list.append(empty);
        }
      }
    } else {
      form.querySelector('[data-native-status]')?.remove();
    }
    try {
      const response = await fetch(form.action, {
        method: 'POST', body, headers: {'X-CSRFToken': body.get('csrfmiddlewaretoken') || ''},
      });
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || 'No se pudo confirmar la operación.');
      if (!isDismiss) {
        const modal = form.closest?.('dialog');
        if (modal && modal.id !== 'inboxPanel' && modal.open) modal.close();
        const details = form.closest?.('details');
        if (details) details.open = false;
        if (typeof form.reset === 'function') form.reset();
        const panel = document.getElementById('inboxPanel');
        const nextUrl = result?.url ? new URL(result.url, location.origin) : null;
        if (panel?.open && nextUrl?.pathname === '/notificaciones/') {
          document.dispatchEvent(new CustomEvent('planos-inbox-refresh'));
        } else {
          location.assign(result.url);
        }
      }
    } catch (error) {
      if (isDismiss) {
        if (noticeId) dismissed.delete(String(noticeId));
        if (card && list) {
          const existingEmpty = list.querySelector('[data-inbox-empty]');
          if (existingEmpty) {
            if (existingEmpty.dataset.nativeCreated === '1') existingEmpty.remove();
            else existingEmpty.hidden = true;
          }
          if (nextSibling && nextSibling.parentElement === list) list.insertBefore(card, nextSibling);
          else list.append(card);
        }
        status.textContent = error.message;
        (card || form).append(status);
      } else {
        document.dispatchEvent(new CustomEvent('planos-inbox-submit-error'));
        status.textContent = error.message;
        form.append(status);
      }
      for (const button of form.querySelectorAll('button[type="submit"]')) {
        button.disabled = false;
        if (originalLabels.has(button)) button.textContent = originalLabels.get(button);
      }
    } finally {
      delete form.dataset.sending;
    }
  }, true);
})();
