// What was typed or chosen in the forms of a page and not sent yet, for the panel or dialog that is about to close
// (vm_panel.js, instance_page.js). A form is compared with what it was when it was first touched: what scripts
// filled in before that is no change of the reader's. One that saves by itself (autosave.js) is left out.
window.unsavedForms = (() => {
    const before = new Map();
    const read = form => JSON.stringify([...new FormData(form)].map(([key, value]) => [key, value instanceof File ? value.name : value]));
    const touch = event => {
        const form = event.target.closest?.('form');
        if (form && form.method === 'post' && !form.matches('[data-autosave], [data-unguarded]') && !before.has(form)) before.set(form, read(form));
    };
    for (const kind of ['pointerdown', 'keydown', 'focusin']) document.addEventListener(kind, touch, true);
    document.addEventListener('submit', event => { before.delete(event.target); }, true);
    return {
        // whether something in root would be lost
        any(root = document) {
            return [...before].some(([form, was]) => form.isConnected && root.contains(form) && read(form) !== was)
                || Boolean(root.querySelector('form[method=post] .is-invalid'));  // refused, and shown again as it was sent
        },
        forget() {
            before.clear();
            document.querySelectorAll('form[method=post] .is-invalid').forEach(field => field.classList.remove('is-invalid'));
        },
    };
})();

// Asks in the dialog itself, above what would be lost: a second dialog would cover it.
window.askUnsaved = (dialog, leave, stay) => {
    const content = dialog.querySelector('.modal-content');
    content.querySelector('.unsaved-bar')?.remove();
    const bar = document.getElementById('unsaved-bar').content.firstElementChild.cloneNode(true);
    bar.querySelector('[data-discard]').onclick = () => { bar.remove(); leave(); };
    bar.querySelector('[data-stay]').onclick = () => { bar.remove(); stay?.(); };
    content.querySelector('.modal-header').after(bar);
    bar.querySelector('[data-stay]').focus();
};

// the settings of a VM on its page, and what is added to a list at its side
document.querySelectorAll('#settings-dialog, .side-dialog').forEach(dialog => dialog.addEventListener('hide.bs.modal', event => {
    if (event.target !== dialog || dialog.dataset.asking || !unsavedForms.any(dialog)) return;
    event.preventDefault();
    askUnsaved(dialog, () => {
        dialog.querySelectorAll('form').forEach(form => {
            form.reset();
            // the choice it opened with shows its fields again
            form.querySelectorAll('input[type=radio]:checked, select').forEach(field => field.dispatchEvent(new Event('change', {bubbles: true})));
        });
        dialog.querySelectorAll('select').forEach(select => select.tomselect?.sync());
        unsavedForms.forget();
        bootstrap.Modal.getInstance(dialog).hide();
    });
}));
