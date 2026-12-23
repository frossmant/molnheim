(() => {
    const progress = document.getElementById('vm-job');
    const workspace = document.getElementById('vm-workspace');
    const url = new URL(location.href);
    url.searchParams.set('fragment', 'job-status');
    const warning = document.createElement('div');
    progress.before(warning);
    async function update() {
        try {
            if (!document.hidden) {
                const response = await fetch(url, {cache: 'no-store', signal: AbortSignal.timeout(10000)});
                // Access can be revoked while the page is open, or the job can delete the VM.
                if (response.redirected || [401, 403, 404].includes(response.status)) return location.reload();
                if (!response.ok) throw Error();
                if (response.status === 204) {
                    if (!progress.hidden) return location.reload();
                } else if (response.ok) {
                    const content = await response.text();
                    if (workspace && !workspace.hidden) {
                        workspace.hidden = true;
                        workspace.inert = true;
                        window.scrollTo(0, 0);
                    }
                    progress.hidden = false;
                    if (progress.innerHTML !== content) progress.innerHTML = content;
                }
                panelFeedback.clear(warning);
            }
        } catch {
            if (!warning.hasChildNodes()) panelFeedback.failed(warning, null, progress.dataset.stale);
        }
        setTimeout(update, 5000);
    }
    setTimeout(update, 5000);
})();
