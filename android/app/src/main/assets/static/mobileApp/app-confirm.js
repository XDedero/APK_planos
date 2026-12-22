(() => {
    const dialog = document.createElement('dialog');
    dialog.className = 'app-confirm';
    dialog.setAttribute('aria-labelledby', 'appConfirmTitle');
    dialog.setAttribute('aria-describedby', 'appConfirmMessage');
    dialog.innerHTML = `<h2 id="appConfirmTitle"></h2>
        <p id="appConfirmMessage"></p>
        <form method="dialog" class="app-confirm-actions">
            <button type="submit" class="btn btn-outline-secondary" value="cancel" autofocus>Cancelar</button>
            <button type="submit" class="btn" value="accept"></button>
        </form>`;
    const title = dialog.querySelector('h2');
    const message = dialog.querySelector('p');
    const accept = dialog.querySelector('[value="accept"]');
    let pending = false;

    dialog.addEventListener('keydown', (event) => {
        if (event.key !== 'Escape') return;
        event.preventDefault();
        event.stopPropagation();
        dialog.close('cancel');
    });

    window.confirmAppAction = (heading, description, action, { danger = false } = {}) => {
        if (pending) return Promise.resolve(false);
        dialog.className = 'app-confirm';
        title.textContent = heading;
        message.replaceChildren();
        message.textContent = description;
        accept.textContent = action;
        accept.className = danger ? 'btn btn-danger' : 'btn btn-primary';
        accept.disabled = false;
        dialog.returnValue = '';
        // Keep the confirmation inside the current Bootstrap focus trap, if any.
        const parent = document.querySelector('.modal.show') || document.body;
        parent.append(dialog);
        pending = true;
        dialog.showModal();
        return new Promise((resolve) => {
            dialog.addEventListener('close', () => {
                pending = false;
                const confirmed = dialog.returnValue === 'accept';
                accept.disabled = false;
                dialog.className = 'app-confirm';
                dialog.remove();
                resolve(confirmed);
            }, { once: true });
        });
    };

    window.confirmPlanDeletion = ({
        name = '',
        date = '',
        markerCount = null,
        cloudKey = '',
        scopeLabel = 'Se eliminará permanentemente de la aplicación, de la base de datos y de Google Drive (sin quedar en la papelera) en todos los dispositivos.',
        duplicateWarning = false,
        actionLabel = 'Sí, eliminar este plano',
    } = {}) => {
        if (pending) return Promise.resolve(false);
        dialog.className = 'app-confirm app-confirm--plan-delete';
        title.textContent = 'Confirmar eliminación de plano';
        message.replaceChildren();

        const summary = document.createElement('div');
        summary.className = 'app-confirm-summary';

        const addRow = (label, value, { strong = false } = {}) => {
            const row = document.createElement('div');
            row.className = 'app-confirm-meta';
            const dt = document.createElement('span');
            dt.className = 'app-confirm-meta-label';
            dt.textContent = label;
            const dd = document.createElement(strong ? 'strong' : 'span');
            dd.className = 'app-confirm-meta-value';
            dd.textContent = value;
            row.append(dt, dd);
            summary.append(row);
        };

        addRow('Plano', name || 'Sin nombre', { strong: true });
        if (date) {
            const parsed = Date.parse(date);
            const formatted = Number.isFinite(parsed) ? new Date(parsed).toLocaleString('es-CL') : String(date);
            addRow('Última modificación', formatted);
        }
        if (markerCount != null) addRow('Botones', String(markerCount));
        if (cloudKey) addRow('Identificador', String(cloudKey).slice(-8));
        addRow('Alcance', scopeLabel);
        message.append(summary);

        if (duplicateWarning) {
            const alert = document.createElement('div');
            alert.className = 'app-confirm-warning';
            alert.setAttribute('role', 'alert');
            alert.textContent = 'Atención: existe otro plano con un nombre parecido en tu biblioteca. Verifica la fecha y el identificador antes de continuar.';
            message.append(alert);
        }

        accept.textContent = actionLabel;
        accept.className = 'btn btn-danger';
        accept.disabled = false;
        dialog.returnValue = '';
        const parent = document.querySelector('.modal.show') || document.body;
        parent.append(dialog);
        pending = true;
        dialog.showModal();
        return new Promise((resolve) => {
            dialog.addEventListener('close', () => {
                pending = false;
                const confirmed = dialog.returnValue === 'accept';
                accept.disabled = false;
                dialog.className = 'app-confirm';
                dialog.remove();
                resolve(confirmed);
            }, { once: true });
        });
    };
})();
