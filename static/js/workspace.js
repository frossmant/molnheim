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
    const alerts = document.getElementById('notifications');
    const storageKey = 'activity:' + alerts.dataset.user;
    let previous;
    try { previous = JSON.parse(sessionStorage.getItem(storageKey)); } catch {}
    function notify() {
        const items = [...jobs.querySelectorAll('[data-notice]')];
        const ids = items.map(item => item.dataset.notice);
        if (previous) {
            for (const item of items.filter(i => !previous.includes(i.dataset.notice)).slice(0, 4)) {
                const toast = document.createElement('div');
                toast.className = 'toast show bg-body shadow d-flex align-items-center gap-2 p-3';
                const content = item.cloneNode(true);
                content.className = 'flex-grow-1 text-break';
                const close = document.createElement('button');
                close.className = 'btn-close';
                close.ariaLabel = alerts.dataset.close;
                close.onclick = () => toast.remove();
                toast.append(content, close);
                alerts.append(toast);
                setTimeout(() => toast.remove(), 9000);
            }
        }
        previous = ids;
        try { sessionStorage.setItem(storageKey, JSON.stringify(ids)); } catch {}
    }
    async function update() {
        if (!document.hidden && !jobs.contains(document.activeElement)) {
            const data = await load(dock.dataset.activity, '[data-running]', jobs);
            if (data) notify();
            counts[0].textContent = data?.running ?? '—';
            counts[1].textContent = data?.alarms ?? '—';
        }
        setTimeout(update, jobs.hidden ? 15000 : 5000);
    }
    update();
})();
