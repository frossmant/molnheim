// The dashboard's heatmap of VMs: coloured and ordered by CPU, memory or disks, and with how many of the busiest.
// On a phone the ten first are shown, and the others when asked for: they stay so when the dashboard is read again.
const heatPhone = matchMedia('(max-width: 575.98px)');
let heatOpen = false;
function drawHeatmap() {
    const box = document.getElementById('heatmap');
    if (!box) return;
    const share = [5, 10, 25, 50, 75, 90];  // as heatmap.STEPS
    const metrics = {cpu: [share, ''], memory: [share, ''], disk: [[1, 5, 10, 25, 50, 100], 'MB/s'], wait: [[1, 2, 5, 10, 25, 50], 'ms']};
    const text = (value, unit) => unit ? formatNumber(value) + ' ' + unit : formatPercent(Math.round(value));
    const get = key => { try { return localStorage.getItem('molnheim.heat.' + key); } catch { return null; } };
    const set = (key, value) => { try { localStorage.setItem('molnheim.heat.' + key, value); } catch {} };
    const count = box.querySelector('#heat-count'), more = box.querySelector('#heat-more');
    more.dataset.all ??= more.textContent;
    function draw(metric) {
        const use = cell => cell.dataset[metric] === '' ? null : Number(cell.dataset[metric]);
        for (const button of box.querySelectorAll('[data-heat]')) {
            const on = button.dataset.heat === metric;
            button.classList.toggle('active', on);
            button.setAttribute('aria-pressed', String(on));
        }
        const [steps, unit] = metrics[metric];
        box.querySelectorAll('.heat-legend i').forEach((mark, i) => {
            mark.nextElementSibling.textContent = i ? '≥ ' + text(steps[i - 1], unit) : '< ' + text(steps[0], unit);
        });
        let shown = 0, folded = 0;
        const few = heatPhone.matches && !heatOpen;
        for (const cells of box.querySelectorAll('.heat-cells')) {
            const sorted = [...cells.children].sort((a, b) => (use(b) ?? -1) - (use(a) ?? -1));
            sorted.forEach((cell, i) => {
                const value = use(cell);
                cell.dataset.step = value === null ? '' : steps.filter(limit => value >= limit).length;
                cell.lastElementChild.textContent = value === null ? '—' : text(value, unit);
                cell.hidden = box.hasAttribute('data-busiest') && (value === null || i >= (count ? Number(count.value) : 25));
                if (!cell.hidden && few && i >= 10) {
                    cell.hidden = true;
                    folded++;
                }
                if (!cell.hidden) shown++;
            });
            const focus = document.activeElement;
            cells.append(...sorted);
            if (cells.contains(focus)) focus.focus();
        }
        more.hidden = !folded && !(heatPhone.matches && heatOpen);
        more.textContent = heatOpen ? more.dataset.less : more.dataset.all;
        if (count) count.hidden = few;
        box.classList.toggle('heat-many', shown > Number(box.dataset.many));
    }
    const chosen = () => get('metric') in metrics ? get('metric') : 'cpu';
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
    more.onclick = () => {
        heatOpen = !heatOpen;
        draw(chosen());
        if (!heatOpen) box.scrollIntoView({block: 'start'});
    };
    draw(chosen());
}
heatPhone.addEventListener('change', drawHeatmap);
drawHeatmap();
