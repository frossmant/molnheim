(() => {
    const panels = document.querySelectorAll('[data-clusters] [data-check]');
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
            panel.replaceChildren(await panelFeedback.fragment(panel.dataset.check, '[data-cluster-result]', 45000));
        } catch {
            panelFeedback.failed(notice, () => check(panel), previous ? panelFeedback.stale : panel.dataset.error);
        } finally {
            delete panel.dataset.pending;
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
})();
