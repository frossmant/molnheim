(() => {
    const panel = document.getElementById('pool-matrix');
    const hosts = [...panel.querySelectorAll('th[data-check]')];
    const labels = panel.dataset;
    async function read(host) {
        try {
            const response = await fetch(host.dataset.check);
            if (!response.ok || response.redirected) return null;
            const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
            if (!doc.querySelector('[data-cluster-result]')) return null;
            return new Map([...doc.querySelectorAll('[data-pool]')].map(a => [a.dataset.pool, a]));
        } catch { return null; }
    }
    let busy = false;
    async function refresh() {
        if (busy || document.hidden) return;
        busy = true;
        try {
            const results = await Promise.all(hosts.map(read));
            const names = new Set(results.flatMap(pools => pools ? [...pools.keys()] : []));
            hosts.forEach(host => { if (host.dataset.iso) names.add(host.dataset.iso); });
            const body = document.createElement('tbody');
            for (const name of [...names].sort()) {
                const row = body.insertRow();
                const title = row.insertCell();
                title.className = 'text-break fw-semibold';
                title.textContent = name;
                const types = new Set();
                let warning = false;
                results.forEach((pools, i) => {
                    const pool = pools?.get(name);
                    const active = pool?.dataset.active === '1';
                    if (pool) types.add(pool.dataset.type);
                    warning ||= !active;
                    const link = document.createElement('a');
                    link.href = pool?.getAttribute('href') || hosts[i].querySelector('a').href;
                    link.className = active ? 'text-success' : 'text-warning';
                    link.textContent = !pools ? labels.error : !pool ? labels.missing :
                        (active ? labels.active : labels.inactive) + ' · ' + pool.dataset.type;
                    if (hosts[i].dataset.iso === name) link.textContent += ' · ISO';
                    row.insertCell().append(link);
                });
                if (warning || types.size > 1) {
                    const note = document.createElement('div');
                    note.className = 'small text-warning';
                    note.textContent = labels.warning;
                    title.append(note);
                }
            }
            if (!names.size) body.insertRow().insertCell().textContent = results.includes(null) ? labels.error : labels.empty;
            panel.querySelector('tbody').replaceWith(body);
        } finally { busy = false; }
    }
    refresh();
    setInterval(refresh, 300000);
    document.addEventListener('visibilitychange', refresh);
})();
