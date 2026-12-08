(() => {
  const notifications = document.getElementById('deviceNotifications');
  if (notifications) {
    const button = notifications.querySelector('button');
    const status = notifications.querySelector('[role="status"]');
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
  const forms = document.querySelectorAll('form[method="post"]');
  for (const form of forms) {
    if (form.id === 'loginForm' || !/\/notificaciones\/|\/desperfectos\/historial\/|\/mi-cuenta\/contrasena\//.test(new URL(form.action).pathname)) continue;
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (form.dataset.sending) return;
      form.dataset.sending = 'true';
      const body = new FormData(form, event.submitter);
      const status = document.createElement('p');
      status.className = 'text-danger small';
      status.setAttribute('role', 'alert');
      form.querySelector('[data-native-status]')?.remove();
      status.dataset.nativeStatus = 'true';
      try {
        const response = await fetch(form.action, {
          method: 'POST', body, headers: {'X-CSRFToken': body.get('csrfmiddlewaretoken') || ''},
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || 'No se pudo confirmar la operación.');
        location.assign(result.url);
      } catch (error) {
        status.textContent = error.message;
        form.append(status);
        for (const button of form.querySelectorAll('button[type="submit"]')) button.disabled = false;
      } finally {
        delete form.dataset.sending;
      }
    }, true);
  }
})();
