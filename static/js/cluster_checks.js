// What cannot be used of the storage of clusters, or of the hosts of a list, which stays as it is.
for (const row of document.querySelectorAll('[data-clusters]')) {
    const box = row.closest('[data-attention]'), panels = row.querySelectorAll('[data-check]');
    // one row for all clusters, shown while one of them has something to tell, and the box while it has any
    const show = () => {
        if (row.dataset.clusters === 'list') return;
        row.hidden = ![...panels].some(panel => panel.dataset.failed || panel.querySelector('details'));
        if (box) box.hidden = row.hidden && !box.dataset.attention;
    };
    let busy = false;
    async function check(panel) {
        if (panel.dataset.pending || window.sessionEnded) return;
        panel.dataset.pending = '1';
        const previous = panel.querySelector('[data-cluster-result]');
        const notice = panel.notice ||= document.createElement('div');
        if (!previous) panel.replaceChildren(notice);
        else panel.prepend(notice);
        if (!previous || notice.hasChildNodes()) panelFeedback.loading(notice);
        try {
            const result = await panelFeedback.fragment(panel.dataset.check, '[data-cluster-result]', 45000);
            const details = result.querySelector('details');
            if (details && previous?.querySelector('details')?.open) details.open = true;
            panel.replaceChildren(result);
            delete panel.dataset.failed;
        } catch {
            panel.dataset.failed = '1';
            panelFeedback.failed(notice, () => check(panel), previous ? panelFeedback.stale : panel.dataset.error);
        } finally {
            delete panel.dataset.pending;
            show();
        }
    }
    async function refresh() {
        if (document.hidden || busy) return;
        busy = true;
        try {
            for (const panel of panels) await check(panel);
        } finally {
            busy = false;
        }
    }
    refresh();
    setInterval(refresh, 300000);
    document.addEventListener('visibilitychange', refresh);
}
