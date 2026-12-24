// Which VMs and hosts, or which patches of one, are installed: the box for all of them, and how many the button is for.
(() => {
    const button = document.getElementById('install-button'), all = document.getElementById('install-all-shown');
    if (!button) return;
    const form = document.getElementById('install-form');  // floats over the list of systems while some are chosen
    const boxes = () => [...document.querySelectorAll('input[type=checkbox][form=install-form]:not(:disabled)')];
    const shown = box => !box.closest('.attention-row')?.hidden;
    function count() {
        const found = boxes(), chosen = found.filter(box => box.checked);
        button.disabled = !chosen.length;
        if (form.classList.contains('chosen-bar')) form.hidden = !chosen.length;
        button.querySelector('[data-count]').textContent = chosen.length || '';
        const seen = found.filter(shown);
        all.checked = seen.length > 0 && seen.every(box => box.checked);
        all.indeterminate = chosen.length > 0 && !all.checked;
        all.disabled = !seen.length;
    }
    all.addEventListener('change', () => {
        for (const box of boxes()) if (shown(box)) box.checked = all.checked;
        count();
    });
    document.addEventListener('change', event => {
        if (event.target.matches('[form=install-form]')) count();
        // what a filter hides is not installed
        if (event.target.closest('#health-filters')) {
            for (const box of boxes()) if (!shown(box)) box.checked = false;
            count();
        }
    });
    form.addEventListener('submit', () => {
        for (const box of boxes()) if (!shown(box)) box.checked = false;
    });
    count();
})();
