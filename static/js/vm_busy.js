// The VM's page while a job works on it opens the tab its address names.
(() => {
    for (const each of document.querySelectorAll('#navbtn [data-bs-toggle]')) {
        // the address follows, so the page opens there again when the job has ended
        each.addEventListener('shown.bs.tab', () => history.replaceState(history.state, '', each.dataset.bsTarget));
        if (each.dataset.bsTarget === location.hash) {
            bootstrap.Tab.getOrCreateInstance(each).show();
            addEventListener('load', () => setTimeout(() => window.scrollTo(0, 0)));  // not to the pane, past the VM's name
        }
    }
})();
