(() => {
    const dock = document.getElementById('work-dock');
    const tree = document.getElementById('work-tree');
    const jobs = document.getElementById('work-jobs');
    const counts = dock.querySelectorAll('b');
    async function load(url, selector, target) {
        try {
            const response = await fetch(url);
            if (!response.ok || response.redirected) throw Error();
            const fragment = new DOMParser().parseFromString(await response.text(), 'text/html').querySelector(selector);
            if (!fragment) throw Error();
            target.replaceChildren(fragment);
            return fragment.dataset;
        } catch {
            target.textContent = '⚠';
        }
    }
    const buttons = dock.querySelectorAll('button');
    function show(id) {
        for (const button of buttons) {
            const pane = document.getElementById(button.getAttribute('aria-controls'));
            pane.hidden = pane.id !== id;
            button.setAttribute('aria-expanded', String(!pane.hidden));
        }
        if (!tree.hidden && !tree.querySelector('[data-tree]')) {
            tree.textContent = '…';
            load(dock.dataset.inventory, '[data-tree]', tree);
        }
        try { sessionStorage.setItem('work-panel', id); } catch {}
    }
    for (const button of buttons) button.onclick = () =>
        show(button.getAttribute('aria-expanded') === 'true' ? '' : button.getAttribute('aria-controls'));
    try { show(sessionStorage.getItem('work-panel') || ''); } catch {}
    document.addEventListener('keydown', e => { if (e.key === 'Escape') show(''); });
    tree.addEventListener('toggle', e => {
        const host = e.target;
        if (host.open && host.dataset.host) {
            load(host.dataset.host, '[data-branches]', host.querySelector('[data-resources]'));
        }
    }, true);
    async function update() {
        if (!document.hidden && !jobs.contains(document.activeElement)) {
            const data = await load(dock.dataset.activity, '[data-running]', jobs);
            counts[0].textContent = data?.running ?? '—';
            counts[1].textContent = data?.alarms ?? '—';
        }
        setTimeout(update, jobs.hidden ? 30000 : 5000);
    }
    update();
})();
