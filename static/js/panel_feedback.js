// Reuse one notice per region. Never put response bodies into error messages.
const panelFeedback = (() => {
    const words = document.currentScript.dataset;
    function loading(box, message = words.loading) {
        clear(box);
        const spinner = document.createElement('span');
        spinner.className = 'spinner-border spinner-border-sm me-2';
        spinner.setAttribute('aria-hidden', 'true');
        box.setAttribute('role', 'status');
        box.setAttribute('aria-busy', 'true');
        box.classList.add('small', 'text-body-secondary', 'py-2');
        box.replaceChildren(spinner, message);
    }
    function clear(box) {
        box.removeAttribute('aria-busy');
        box.replaceChildren();
        box.classList.remove('text-body-secondary', 'text-warning-emphasis', 'py-2', 'text-break');
    }
    function failed(box, retry, message = words.failed) {
        clear(box);
        box.setAttribute('role', 'status');
        box.classList.add('small', 'text-warning-emphasis', 'py-2', 'text-break');
        const icon = document.createElement('i');
        icon.className = 'bi bi-exclamation-triangle me-2';
        icon.setAttribute('aria-hidden', 'true');
        box.append(icon, message);
        if (retry && !window.sessionEnded) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'btn btn-sm btn-outline-secondary ms-2';
            button.textContent = words.retry;
            button.onclick = retry;
            box.append(button);
        }
    }
    function notice(parent) {
        const box = document.createElement('div');
        parent.replaceChildren(box);
        return box;
    }
    async function fragment(url, selector, timeout = 30000) {
        const response = await panelFetch(url, AbortSignal.timeout(timeout));
        const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
        const result = doc.querySelector(selector);
        if (!result) throw Error();
        return result;
    }
    return {loading, failed, clear, notice, fragment, stale: words.stale, unavailable: words.unavailable};
})();
