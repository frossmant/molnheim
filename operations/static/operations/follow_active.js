// Keep the last reading across transient failures and never overlap requests.
(() => {
    const panel = document.getElementById('job-updates');
    if (!panel) return;
    const warning = document.getElementById('job-refresh-error');
    let timer, pending = false, dirty = false, failures = 0, activity;
    const busy = () => document.hidden || window.sessionEnded ||
        document.querySelector('form :focus, .modal.show, dialog[open]') ||
        !window.getSelection().isCollapsed;
    function schedule(delay) {
        clearTimeout(timer);
        if (!pending && !document.hidden && !window.sessionEnded &&
            (dirty || failures || panel.dataset.follow === 'yes')) {
            timer = setTimeout(refresh, delay);
        }
    }
    async function refresh() {
        if (pending) return;
        if (busy()) return schedule(2000);
        pending = true;
        dirty = false;
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 15000);
        try {
            const response = await fetch(location.href, {signal: controller.signal, cache: 'no-store'});
            if (!response.ok || response.redirected) throw Error();
            const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
            const next = doc.getElementById('job-updates');
            if (!next) throw Error();
            if (busy()) {
                dirty = true;
                return;
            }
            const search = panel.querySelector('form[data-filter-form]');
            if (search) next.querySelector('form[data-filter-form]')?.replaceWith(search);
            const left = panel.querySelector('.table-responsive')?.scrollLeft;
            panel.replaceChildren(...next.childNodes);
            if (left) panel.querySelector('.table-responsive')?.scrollTo(left, 0);
            panel.dataset.follow = next.dataset.follow;
            failures = 0;
            warning.hidden = true;
        } catch {
            failures++;
            warning.hidden = false;
        } finally {
            pending = false;
            clearTimeout(timeout);
            schedule(failures ? Math.min(30000, 3000 * 2 ** failures) : 3000);
        }
    }
    if (panel.hasAttribute('data-list')) {
        // Reuse the activity drawer's lightweight polling when the list is idle.
        document.addEventListener('job-activity', event => {
            if (activity !== event.detail && (activity !== undefined || !event.detail.startsWith('0/'))) {
                dirty = true;
                if (!failures) schedule(0);
            }
            activity = event.detail;
        });
    }
    document.addEventListener('visibilitychange', () => schedule(0));
    window.addEventListener('online', () => schedule(0));
    schedule(3000);
})();
