document.addEventListener('click', event => {
    const open = event.target.closest('[data-open-dialog]');
    if (open) {
        const dialog = document.getElementById(open.dataset.openDialog);
        if (dialog && !dialog.open) dialog.showModal();
    }
    if (event.target.closest('[data-close-dialog]')) event.target.closest('dialog')?.close();
});

document.addEventListener('change', ({ target }) => {
    if (target.name === 'full_maintenance') {
        const fields = target.form.querySelector('[data-maintenance-fields]');
        fields.hidden = fields.disabled = !target.checked;
    }
    if (target.matches('select[name="repair_decision"], select[name="maintenance_decision"]')) {
        target.closest('fieldset').querySelector('[data-feedback]').hidden = target.value !== 'reject';
    }
});
