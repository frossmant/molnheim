(() => {
    const progress = document.getElementById('vm-job');
    const workspace = document.getElementById('vm-workspace');
    const url = new URL(location.href);
    url.searchParams.set('fragment', 'job-status');
    const warning = document.createElement('div');
    progress.before(warning);
    function lockChanges() {
        if (!workspace || workspace.hasAttribute("data-restarting")) return;
        workspace.setAttribute("data-restarting", "");
        const lock = () => {
            for (const control of workspace.querySelectorAll(
                'form[method="post" i] :is(button,input,select,textarea), [data-job-action], #power, [data-bs-target="#fix-dialog"]'
            )) {
                if (!control.inert) control.inert = true;
            }
        };
        lock();
        // Some settings are fetched when their tab opens.
        new MutationObserver(lock).observe(workspace, {childList: true, subtree: true});
        workspace.addEventListener("submit", event => {
            if (event.target.method === "post") {
                event.preventDefault();
                event.stopImmediatePropagation();
            }
        }, true);
    }
    if (progress.querySelector("[data-restarting]")) lockChanges();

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
                    progress.hidden = false;
                    if (progress.innerHTML !== content) progress.innerHTML = content;
                    // the inventory shows the same percentage, and would be up to half a minute behind
                    document.dispatchEvent(new CustomEvent('vm:progress', {detail: {
                        uuid: progress.dataset.uuid, percent: progress.querySelector('progress[value]')?.value}}));
                    const restart = progress.querySelector("[data-restarting]");
                    // Stop all live pollers and switch to the database-only page once.
                    if (workspace && !restart) return location.reload();
                    if (workspace && !workspace.hidden && !(restart && workspace.hasAttribute("data-restarting"))) {
                        for (const dialog of workspace.querySelectorAll(".modal.show")) {
                            bootstrap.Modal.getInstance(dialog)?.hide();
                        }
                        lockChanges();
                    }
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
