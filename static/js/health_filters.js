const healthFilters = (() => {
    const bar = document.getElementById('health-filters');
    const selects = [...bar.querySelectorAll('[data-filter]')];
    const scopes = [...document.querySelectorAll('[data-scope]')];
    const severity = bar.querySelector('[data-filter=severity]');
    const location = selects.filter(s => s !== severity);
    const matches = (row, fields = location) => fields.every(s => !s.value || row.dataset[s.dataset.filter] === s.value);
    const accepts = row => !severity?.value || row.querySelector('[data-level]')?.dataset.level === severity.value;
    const report = (visible, total) => {
        bar.querySelector('output').textContent = visible + ' / ' + total;
    };
    function update() {
        for (const [index, select] of location.entries()) {
            const previous = select.value;
            const eligible = scopes.filter(row => matches(row, location.slice(0, index)));
            const names = new Set(eligible.map(row => row.dataset[select.dataset.filter]).filter(Boolean));
            select.length = 1;
            for (const name of [...names].sort((a,b) => a.localeCompare(b))) select.add(new Option(name, name));
            if (names.has(previous)) select.value = previous;
        }
        if (document.getElementById('tuning-list')) {
            bar.dispatchEvent(new Event('filter'));
            return;
        }
        const rows = document.querySelectorAll('.attention-row');
        if (rows.length) {
            for (const row of rows) row.hidden = !matches(row) || !accepts(row);
            for (const section of document.querySelectorAll('[data-health-section]')) {
                const count = section.querySelectorAll('.attention-row:not([hidden])').length;
                section.hidden = !count;
                const total = section.querySelector('[data-total]');
                // the page may list only the newest of a section: its own total stands until a filter is on
                total.dataset.all ??= total.textContent;
                total.textContent = selects.some(s => s.value) ? count : total.dataset.all;
            }
            const global = document.querySelector('[data-global]');
            if (global) global.hidden = selects.some(s => s.value);
            report([...rows].filter(row => !row.hidden).length, rows.length);
        } else {
            for (const row of document.querySelectorAll('tr[data-scope]')) row.hidden = !matches(row);
            for (const heading of document.querySelectorAll('tbody:has([data-scope]) .table-active')) {
                let next = heading.nextElementSibling;
                while (next?.hidden && next.hasAttribute('data-scope')) next = next.nextElementSibling;
                heading.hidden = !next?.hasAttribute('data-scope');
            }
            report(scopes.filter(row => !row.hidden).length, scopes.length);
        }
    }
    bar.addEventListener('change', update);
    bar.querySelector('button').onclick = () => {
        for (const select of selects) select.value = '';
        update();
    };
    const qemu = document.getElementById('host-qemu');
    if (qemu) new MutationObserver(update).observe(qemu, {childList:true});
    bar.hidden = false;
    update();
    return {bar, matches, accepts, report};
})();
