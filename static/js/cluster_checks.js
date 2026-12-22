(() => {
    const panels = document.querySelectorAll('[data-clusters] [data-check]');
    let busy = false;
    async function refresh() {
        if (document.hidden || busy) return;
        busy = true;
        try {
            for (const panel of panels) {
                try {
                    const response = await fetch(panel.dataset.check);
                    if (!response.ok || response.redirected) throw Error();
                    const fragment = new DOMParser().parseFromString(await response.text(), 'text/html')
                        .querySelector('[data-cluster-result]');
                    if (!fragment) throw Error();
                    panel.replaceChildren(fragment);
                } catch {
                    panel.textContent = panel.dataset.error;
                }
            }
        } finally {
            busy = false;
        }
    }
    refresh();
    setInterval(refresh, 300000);
    document.addEventListener('visibilitychange', refresh);
})();
