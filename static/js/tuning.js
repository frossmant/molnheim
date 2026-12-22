(() => {
    const list = document.getElementById('tuning-list');
    async function check(panel, form) {
        const token = panel.token = {};
        try {
            const response = await fetch(panel.dataset.review, form ? {method:'POST', body:form} : {});
            if (!response.ok || response.redirected) throw Error();
            const fragment = new DOMParser().parseFromString(await response.text(), 'text/html').querySelector('[data-findings]');
            if (!fragment) throw Error();
            if (panel.token === token) panel.replaceChildren(fragment);
        } catch {
            if (panel.token === token) panel.textContent = list.dataset.error;
        } finally {
            display();
        }
    }
    list.addEventListener('submit', event => {
        event.preventDefault();
        const data = new FormData(event.target);
        data.set('action', event.submitter.value);
        event.submitter.disabled = true;
        check(event.target.closest('[data-review]'), data);
    });
    const panels = Array.from(list.querySelectorAll('[data-review]'));
    const muted = document.getElementById('show-muted');
    const status = document.getElementById('scan-status');
    let scanning = false;
    function display() {
        for (const panel of panels) {
            panel.parentElement.hidden = !(panel.querySelector('[value=ack]') ||
                (muted.checked && panel.querySelector('details')) || panel.textContent === list.dataset.error);
        }
        document.getElementById('tuning-empty').hidden = scanning || panels.some(p => !p.parentElement.hidden);
    }
    muted.onchange = display;
    async function refresh() {
        if (scanning || document.hidden || list.querySelector('details[open], :focus')) return;
        scanning = true;
        const queue = panels.slice();
        async function scan() {
            while (queue.length) await check(queue.shift());
        }
        await Promise.all([scan(), scan()]);
        scanning = false;
        status.textContent = new Date().toLocaleTimeString();
        display();
    }
    refresh();
    setInterval(refresh, 300000);
    document.addEventListener('visibilitychange', refresh);
})();
