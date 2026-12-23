(() => {
    const controls = document.getElementById('pool-controls');
    const matrix = document.getElementById('pool-matrix');
    const refresh = document.getElementById('pool-refresh');
    let busy = false;
    function editing() {
        return document.querySelector('.modal.show, .modal[aria-modal], #pool-matrix details[open]');
    }
    async function load(manual = false) {
        if (busy || document.hidden || (!manual && editing())) return;
        busy = true;
        refresh.disabled = true;
        try {
            const response = await fetch(controls.dataset.url + '&matrix=1', {cache: 'no-store', signal: AbortSignal.timeout(45000)});
            if (!response.ok || response.redirected) throw Error();
            const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
            const modal = doc.getElementById('pool-role');
            const result = doc.getElementById('matrix-result');
            if (!modal || !result) throw Error();
            if (!manual && editing()) return;
            const old = document.getElementById('pool-role');
            if (old) {
                bootstrap.Modal.getInstance(old)?.dispose();
                old.remove();
            }
            if (matrix) matrix.replaceChildren(result);
            document.body.append(modal);
            const form = modal.querySelector('form');
            modal.addEventListener('show.bs.modal', event => {
                const button = event.relatedTarget;
                const role = button.dataset.poolRole;
                modal.querySelector('h2').textContent = button.textContent;
                form.elements.role.value = role;
                const select = form.elements.pool;
                if (select) {
                    select.value = [...select.options].find(o => o.dataset[role] === '1')?.value || '';
                    modal.querySelector('[data-backup-note]').hidden = role !== 'backup';
                }
            });
            if (controls.hasAttribute('data-writable')) {
                document.querySelectorAll('[data-pool-role]').forEach(button => { button.disabled = false; });
            }
        } catch {
            (matrix || controls).textContent = controls.dataset.error;
            document.querySelectorAll('[data-pool-role]').forEach(button => { button.disabled = true; });
        } finally {
            busy = false;
            refresh.disabled = false;
        }
    }
    refresh.addEventListener('click', () => load(true));
    document.addEventListener('visibilitychange', () => load());
    setInterval(load, 60000);
    load();
})();
