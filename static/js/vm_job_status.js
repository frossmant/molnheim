(() => {
    const progress = document.getElementById('vm-job');
    const workspace = document.getElementById('vm-workspace');
    const url = new URL(location.href);
    url.searchParams.set('fragment', 'job-status');
    async function update() {
        try {
            if (!document.hidden) {
                const response = await fetch(url, {cache: 'no-store', signal: AbortSignal.timeout(10000)});
                if (response.redirected) return location.reload();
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
            }
        } catch { /* Keep the last reading and retry. */ }
        setTimeout(update, 5000);
    }
    setTimeout(update, 5000);
})();
