(() => {
    const dock = document.getElementById('work-dock');
    const tree = document.getElementById('work-tree');
    const jobs = document.getElementById('work-jobs');
    const counts = document.querySelectorAll('#navbar [data-count]');
    async function load(url, selector, target) {
        try {
            const response = await fetch(url);
            if (!response.ok || response.redirected) throw Error();
            const fragment = new DOMParser().parseFromString(await response.text(), 'text/html').querySelector(selector);
            if (!fragment) throw Error();
            // Keep keyboard focus in the drawer while still checking for new completions.
            if (target !== jobs || !jobs.contains(document.activeElement)) target.replaceChildren(fragment);
            return fragment;
        } catch {
            target.textContent = '⚠';
        }
    }
    for (const button of document.querySelectorAll('#navbar [aria-controls="work-jobs"], #navbar [aria-controls="work-tree"]')) {
        button.onclick = () => {
            tree.hidden = button.getAttribute('aria-controls') !== tree.id;
            jobs.hidden = !tree.hidden;
            document.getElementById('work-title').textContent = button.title;
            dock.showModal();
            if (!tree.hidden) {
                tree.textContent = '…';
                load(dock.dataset.inventory, '[data-tree]', tree);
            }
        };
    }
    const alerts = document.getElementById('notifications');
    const storageKey = 'activity:' + alerts.dataset.user;
    let previous;
    try { previous = JSON.parse(sessionStorage.getItem(storageKey)); } catch {}
    const pending = [];
    function drain() {
        while (pending.length && alerts.childElementCount < 4) {
            const item = pending.shift();
            const toast = document.createElement('div');
            toast.className = 'toast show bg-body shadow d-flex align-items-center gap-2 p-3';
            const content = item.cloneNode(true);
            content.className = 'flex-grow-1 text-break d-flex flex-wrap gap-1';
            content.querySelectorAll('progress,time').forEach(element => element.remove());
            const close = document.createElement('button');
            close.className = 'btn-close';
            close.ariaLabel = alerts.dataset.close;
            function dismiss() {
                if (!toast.isConnected) return;
                toast.remove();
                drain();
            }
            close.onclick = dismiss;
            toast.append(content, close);
            alerts.append(toast);
            setTimeout(dismiss, 9000);
        }
    }
    function notify(fragment) {
        const items = [...fragment.querySelectorAll('[data-notice]')];
        const ids = items.map(item => item.dataset.notice);
        if (previous) {
            const fresh = items.filter(i => !previous.includes(i.dataset.notice));
            const routine = fresh.filter(i => i.dataset.notice.startsWith('maintenance-'));
            pending.push(...fresh.filter(i => !i.dataset.notice.startsWith('maintenance-')));
            if (routine.length) {
                const summary = fragment.querySelector('[data-maintenance]').cloneNode(true);
                summary.lastElementChild.textContent = '× ' + routine.length;
                pending.push(summary);
            }
            drain();
        }
        previous = ids;
        try { sessionStorage.setItem(storageKey, JSON.stringify(ids)); } catch {}
    }
    async function update() {
        if (!document.hidden) {
            const fragment = await load(dock.dataset.activity, '[data-running]', jobs);
            if (fragment) notify(fragment);
            const data = fragment?.dataset;
            let changed = false;
            for (const badge of counts) {
                const value = data?.[badge.dataset.count] ?? '—';
                if (badge.firstElementChild.textContent === value) continue;
                badge.hidden = value === '0';
                badge.firstElementChild.textContent = value;
                badge.lastElementChild.textContent = badge.title + ' ' + value;
                if (badge.dataset.count === 'alarms') {
                    badge.parentElement.setAttribute('aria-label', badge.hidden ? badge.title : badge.lastElementChild.textContent);
                }
                changed = true;
            }
            if (changed) document.dispatchEvent(new Event('nav-counts'));
        }
        setTimeout(update, 5000);
    }
    update();
})();
