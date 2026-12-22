(() => {
    const list = document.getElementById('tuning-list');
    async function check(panel, form) {
        try {
            const response = await fetch(panel.dataset.review, form ? {method:'POST', body:form} : {});
            if (!response.ok || response.redirected) throw Error();
            const fragment = new DOMParser().parseFromString(await response.text(), 'text/html').querySelector('[data-findings]');
            if (!fragment) throw Error();
            panel.replaceChildren(fragment);
        } catch {
            panel.textContent = list.dataset.error;
        }
    }
    list.addEventListener('submit', event => {
        event.preventDefault();
        const data = new FormData(event.target);
        data.set('action', event.submitter.value);
        event.submitter.disabled = true;
        check(event.target.closest('[data-review]'), data);
    });
    list.addEventListener('click', async event => {
        const row = event.target.closest('[data-reading]');
        if (!row || event.target.tagName !== 'BUTTON') return;
        const output = row.querySelector('output');
        event.target.disabled = true;
        output.textContent = '…';
        try {
            const url = new URL(row.dataset.reading, location.href);
            const first = await (await fetch(url)).json();
            let data = first;
            if (first.sample && first.memdata.total) {
                url.searchParams.set('sample', first.sample);
                await new Promise(resolve => setTimeout(resolve, 5000));
                data = await (await fetch(url)).json();
            }
            const cpu = data.cpudata == null ? '—' : data.cpudata + '%';
            const mem = data.memdata;
            const ram = mem.total ? Math.round(mem.used / 1024) + ' / ' + Math.round(mem.total / 1024) + ' MiB' : '—';
            output.textContent = cpu + ' · ' + ram + ' · ' + data.timeline;
        } catch {
            output.textContent = list.dataset.error;
        } finally {
            event.target.disabled = false;
        }
    });
    const panels = Array.from(list.querySelectorAll('[data-review]'));
    async function scan() {
        while (panels.length) await check(panels.shift());
    }
    scan();
    scan();
})();
