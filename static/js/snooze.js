// The dialog that hides a finding for a while: opened by a button with data-snooze, also one that was loaded later.
(() => {
    const dialog = document.getElementById('snooze-dialog'), form = dialog.querySelector('form');
    const until = form.elements.until;
    document.addEventListener('click', event => {
        const button = event.target.closest('[data-snooze]');
        if (!button) return;
        event.preventDefault();
        form.elements.kind.value = button.dataset.snooze;
        form.elements.key.value = button.dataset.key;
        form.elements.title.value = button.dataset.title;
        document.getElementById('snooze-about').textContent = button.dataset.title;
        bootstrap.Modal.getOrCreateInstance(dialog).show();
    });
    form.addEventListener('change', event => {
        if (event.target.name !== 'days') return;
        until.hidden = event.target.value !== '';
        until.required = !until.hidden;
    });
})();
