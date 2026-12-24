// The dashboard's heatmap of VMs: coloured and ordered by CPU or memory, and with how many of the busiest.
function drawHeatmap() {
    const box = document.getElementById('heatmap');
    if (!box) return;
    const steps = [5, 10, 25, 50, 75, 90];  // as heatmap.STEPS
    const get = key => { try { return localStorage.getItem('molnheim.heat.' + key); } catch { return null; } };
    const set = (key, value) => { try { localStorage.setItem('molnheim.heat.' + key, value); } catch {} };
    const count = box.querySelector('#heat-count');
    function draw(metric) {
        const use = cell => cell.dataset[metric] === '' ? null : Number(cell.dataset[metric]);
        for (const button of box.querySelectorAll('[data-heat]')) {
            const on = button.dataset.heat === metric;
            button.classList.toggle('active', on);
            button.setAttribute('aria-pressed', String(on));
        }
        let shown = 0;
        for (const cells of box.querySelectorAll('.heat-cells')) {
            const sorted = [...cells.children].sort((a, b) => (use(b) ?? -1) - (use(a) ?? -1));
            sorted.forEach((cell, i) => {
                const value = use(cell);
                cell.dataset.step = value === null ? '' : steps.filter(limit => value >= limit).length;
                cell.lastElementChild.textContent = value === null ? '—' : formatPercent(Math.round(value));
                cell.hidden = box.hasAttribute('data-busiest') && (value === null || i >= (count ? Number(count.value) : 25));
                if (!cell.hidden) shown++;
            });
            const focus = document.activeElement;
            cells.append(...sorted);
            if (cells.contains(focus)) focus.focus();
        }
        box.classList.toggle('heat-many', shown > Number(box.dataset.many));
    }
    const chosen = () => get('metric') === 'memory' ? 'memory' : 'cpu';
    if (count) {
        if ([...count.options].some(option => option.value === get('count'))) count.value = get('count');
        for (const option of count.options) option.defaultSelected = option.selected;  // no unsaved choice (dashboard.js)
        count.onchange = () => {
            set('count', count.value);
            for (const option of count.options) option.defaultSelected = option.selected;
            draw(chosen());
        };
    }
    for (const button of box.querySelectorAll('[data-heat]')) button.onclick = () => {
        set('metric', button.dataset.heat);
        draw(button.dataset.heat);
    };
    draw(chosen());
}
drawHeatmap();
