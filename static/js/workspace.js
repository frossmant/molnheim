(() => {
    const dock = document.getElementById('work-dock');
    const tree = document.getElementById('work-tree');
    const jobs = document.getElementById('work-jobs');
    const counts = document.querySelectorAll('#navbar [data-count]');
    async function load(url, selector, target) {
        if (target.pending || window.sessionEnded) return;
        target.pending = true;
        const notice = target.notice ||= document.createElement('div');
        const previous = target.querySelector(selector);
        if (!previous) {
            target.replaceChildren(notice);
            panelFeedback.loading(notice);
        }
        try {
            const fragment = await panelFeedback.fragment(url, selector, 15000);
            notice.remove();
            // Keep keyboard focus in the drawer while still checking for new completions.
            if (target !== jobs || !jobs.contains(document.activeElement)) target.replaceChildren(fragment);
            return fragment;
        } catch {
            target.prepend(notice);
            panelFeedback.failed(notice, target === jobs ? null : () => load(url, selector, target),
                previous ? panelFeedback.stale : undefined);
        } finally {
            target.pending = false;
        }
    }
    for (const button of document.querySelectorAll('#navbar [aria-controls="work-jobs"], #navbar [aria-controls="work-tree"]')) {
        button.onclick = () => {
            tree.hidden = button.getAttribute('aria-controls') !== tree.id;
            jobs.hidden = !tree.hidden;
            document.getElementById('work-title').textContent = button.title;
            dock.showModal();
            if (!tree.hidden) {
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
            content.className = 'flex-grow-1 text-break d-flex align-items-baseline gap-2 text-reset text-decoration-none';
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
    // the page, or the panel over it, tells how what was done on it went: not said twice
    function told() {
        let panel = null;
        try { panel = document.querySelector('#vm-panel iframe')?.contentDocument; } catch {}
        return [document, panel].some(page => page?.querySelector('#messages .alert'));
    }
    function notify(fragment) {
        const items = [...fragment.querySelectorAll('[data-notice]')];
        const ids = items.map(item => item.dataset.notice);
        if (previous) {
            const fresh = items.filter(i => !previous.includes(i.dataset.notice) && !('here' in i.dataset && told()));
            pending.push(...fresh);
            drain();
        }
        previous = ids;
        try { sessionStorage.setItem(storageKey, JSON.stringify(ids)); } catch {}
    }
    async function update() {
        if (window.sessionEnded) return;
        if (!document.hidden) {
            const fragment = await load(dock.dataset.activity, '[data-running]', jobs);
            if (fragment) {
                notify(fragment);
                const latest = fragment.querySelector('[data-notice^="job-"]')?.dataset.notice || "";
                document.dispatchEvent(new CustomEvent("job-activity", {
                    detail: fragment.dataset.running + "/" + latest
                }));
            }
            const data = fragment?.dataset;
            let changed = false;
            for (const badge of counts) {
                const value = data?.[badge.dataset.count] ?? '—';
                if (badge.firstElementChild.textContent === value) continue;
                badge.hidden = value === '0';
                badge.firstElementChild.textContent = value;
                badge.lastElementChild.textContent = badge.title + ' ' + value;
                if (badge.dataset.count === 'alarms' && badge.parentElement.hasAttribute('aria-label')) {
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
