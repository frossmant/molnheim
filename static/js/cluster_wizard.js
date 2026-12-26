// A new cluster's steps (vm_wizard.js moves between them): its redundancy group has the hosts chosen before
(() => {
    const form = document.getElementById('cluster-wizard'), hosts = [...form.querySelectorAll('[name=hosts]')];
    // only the hosts chosen for the cluster can be in its redundancy group
    function group() {
        form.querySelector('[data-with-group]').hidden = !form.elements.mode.value;
        const pool = form.querySelector('[data-side=""] .rg-hosts');
        for (const box of hosts) {
            const card = form.querySelector(`[data-host="${box.value}"]`);
            card.hidden = !box.checked;
            if (!box.checked && card.parentElement !== pool) {
                pool.append(card);
                card.querySelector('input').value = '';
            }
        }
        form.querySelector('[data-board]').dispatchEvent(new Event('redraw'));
    }
    form.addEventListener('change', group);
    group();
})();
