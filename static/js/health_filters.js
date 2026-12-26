const healthFilters = (() => {
    const bar = document.getElementById('health-filters');
    const selects = [...bar.querySelectorAll('[data-filter]')];
    const scopes = () => [...document.querySelectorAll('[data-scope]')];  // a list may be read again (attention.js)
    const severity = bar.querySelector('[data-filter=severity]');
    const location = selects.filter(s => s !== severity);
    const matches = (row, fields = location) => fields.every(s => !s.value || row.dataset[s.dataset.filter] === s.value);
    const accepts = row => !severity?.value || row.querySelector('[data-level]')?.dataset.level === severity.value;
    const report = (visible, total) => {
        const output = bar.querySelector('output');
        output.textContent = (visible === total ? output.dataset.all : output.dataset.some.replace('%(shown)s', visible)).replace('%(count)s', total);
    };
    let whole = false;
    const rest = document.getElementById('health-rest');
    if (rest) rest.onclick = () => { whole = true; update(); };
    function update() {
        const set = selects.filter(select => select.value).length;
        on.hidden = !set;
        on.textContent = set;
        chips.replaceChildren(...selects.filter(select => select.value).map(select => {
            const chip = document.createElement('button'), text = select.selectedOptions[0].text;
            chip.type = 'button';
            chip.className = 'btn btn-sm btn-outline-secondary';
            chip.textContent = text + ' ×';
            chip.setAttribute('aria-label', chips.dataset.remove.replace('%(name)s', text));
            chip.onclick = () => { select.value = ''; update(); toggle.focus(); };
            return chip;
        }));
        for (const [index, select] of location.entries()) {
            const previous = select.value;
            const eligible = scopes().filter(row => matches(row, location.slice(0, index)));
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
            for (const row of rows) {
                row.hidden = !matches(row) || !accepts(row);
                for (const id of row.querySelectorAll('input[name=id][form]')) id.disabled = row.hidden;  // of its group's button
            }
            const found = [...rows].filter(row => !row.hidden);
            // a long list shows its first, the gravest, until asked for the rest
            const first = whole ? Infinity : Number(document.getElementById('health-list').dataset.first);
            const tops = [];  // single rows, and groups with a row that is shown
            for (const top of document.getElementById('health-list').children) {
                if (top.matches('.health-group, .health-vm')) {
                    const shown = [...top.querySelectorAll('.attention-row')].filter(row => !row.hidden);
                    top.hidden = !shown.length;
                }
                if (top.matches('.health-group')) {
                    const shown = [...top.querySelectorAll('.attention-row')].filter(row => !row.hidden);
                    top.querySelector('[data-count]').textContent = shown.length;
                    top.querySelector('[data-names]').textContent = shown.map(row => row.dataset.name).join(', ');
                }
                if (!top.hidden) tops.push(top);
            }
            for (const top of tops.slice(first)) top.hidden = true;
            rest.hidden = tops.length <= first;
            rest.textContent = rest.dataset.text.replace('%(count)s', found.length);
            const global = document.querySelector('[data-global]');
            if (global) global.hidden = selects.some(s => s.value);
            report(found.length, rows.length);
        } else {
            for (const row of document.querySelectorAll('tr[data-scope]')) row.hidden = !matches(row);
            for (const heading of document.querySelectorAll('tbody:has([data-scope]) .table-active')) {
                let next = heading.nextElementSibling;
                while (next?.hidden && next.hasAttribute('data-scope')) next = next.nextElementSibling;
                heading.hidden = !next?.hasAttribute('data-scope');
            }
            report(scopes().filter(row => !row.hidden).length, scopes().length);
        }
    }
    bar.addEventListener('change', update);
    // the choices are folded in (molnheim.css), and those made are shown beside the button
    const toggle = bar.querySelector('[data-filters-toggle]'), chips = bar.querySelector('[data-chips]'), on = bar.querySelector('[data-filters-on]');
    toggle.onclick = () => toggle.setAttribute('aria-expanded', String(bar.classList.toggle('filters-open')));
    bar.querySelector('[data-filters-clear]').onclick = () => {
        for (const select of selects) select.value = '';
        for (const button of document.querySelectorAll('#kinds [aria-pressed=true]')) button.click();
        update();
    };
    const qemu = document.getElementById('host-qemu');
    if (qemu) new MutationObserver(update).observe(qemu, {childList:true});
    bar.hidden = false;
    update();
    return {bar, matches, accepts, report, update};
})();
