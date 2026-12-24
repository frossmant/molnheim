// The VM's page while a job works on it opens the tab its address names.
(() => {
    for (const each of document.querySelectorAll('#navbtn [role=tab]')) {
        // the address follows, so the page opens there again when the job has ended
        each.addEventListener('shown.bs.tab', () => history.replaceState(history.state, '', each.dataset.bsTarget));
        if (each.dataset.bsTarget === location.hash) {
            bootstrap.Tab.getOrCreateInstance(each).show();
            addEventListener('load', () => setTimeout(() => window.scrollTo(0, 0)));  // not to the pane, past the VM's name
        }
    }
    const backups = document.getElementById('backups-dialog');
    backups?.addEventListener('shown.bs.modal', () => history.replaceState(history.state, '', '#backups'));
    backups?.addEventListener('hidden.bs.modal', event => {
        if (event.target === backups && !backups.dataset.asking) history.replaceState(history.state, '', location.pathname + location.search);
    });
    if (backups && location.hash === '#backups') bootstrap.Modal.getOrCreateInstance(backups).show();
})();
