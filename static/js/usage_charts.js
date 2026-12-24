// The kept use of VMs (instances/usage.py): five charts in a [data-usage] element, a line per VM.
// drawUsage(box, [url], hours) reads and draws; again for another range or other VMs.
(() => {
    const metrics = [['cpu', '%', 100], ['memory', '%', 100], ['disk', 'MB/s'], ['network', 'Mbit/s'], ['wait', 'ms']];
    const colour = i => 'hsl(' + (i * 137 + 213) % 360 + ' 70% ' +
        (getComputedStyle(document.documentElement).getPropertyValue('--chart-lightness').trim() || '40%') + ')';
    const day = 86400000;
    let latest = 0;

    function dataset(name, i, points, column, gap) {
        const data = [];
        for (const point of points) {
            // a gap where nothing was read: the VM was off, or the worker
            if (data.length && point[0] - data.at(-1).x > gap) data.push({x: data.at(-1).x + 1, y: null});
            data.push({x: point[0], y: point[column]});
        }
        return {label: name, data, borderColor: colour(i), backgroundColor: colour(i), borderWidth: 2, pointRadius: data.length < 3 ? 3 : 0};
    }

    window.drawUsage = async (box, urls, hours) => {
        const mine = box.usageRequest = ++latest;
        const notice = box.querySelector('[data-usage-notice]');
        panelFeedback.loading(notice);
        let answers;
        try {
            answers = await Promise.all(urls.map(async url => {
                const target = new URL(url, location.href);
                target.searchParams.set('hours', hours);
                return (await panelFetch(target, AbortSignal.timeout(30000))).json();
            }));
        } catch {
            if (mine === box.usageRequest) panelFeedback.failed(notice, () => drawUsage(box, urls, hours));
            return;
        }
        if (mine !== box.usageRequest) return;
        panelFeedback.clear(notice);
        const empty = answers.every(answer => !answer.points.length);
        box.querySelector('[data-usage-empty]').hidden = !empty;
        const now = Date.now(), start = now - hours * 3600000;
        // averaged to about 400 points; an older one stands for an hour or a day
        const gap = hours > 1440 ? 2.5 * day : Math.max(hours > 168 ? 3 * 3600000 : 1200000, hours * 3600000 / 130);
        const style = getComputedStyle(box);
        const grid = {color: style.getPropertyValue('--bs-border-color')};
        const tick = x => {
            const [date, clock] = localTime(new Date(x), 'm').split(' ');
            return hours > 48 ? date.slice(5) : clock;
        };
        metrics.forEach(([key, unit, max], column) => {
            const canvas = box.querySelector('canvas[data-usage-metric=' + key + ']');
            canvas.closest('section').hidden = empty;
            Chart.getChart(canvas)?.destroy();
            if (empty) return;
            new Chart(canvas, {
                type: 'line',
                data: {datasets: answers.map((answer, i) => dataset(answer.name, i, answer.points, column + 1, gap))},
                options: {
                    animation: false, maintainAspectRatio: false, color: style.color,
                    interaction: {mode: 'nearest', axis: 'x', intersect: false},
                    scales: {
                        x: {type: 'linear', min: start, max: now, grid, ticks: {color: style.color, maxRotation: 0, maxTicksLimit: 8, callback: tick}},
                        y: {min: 0, max, suggestedMax: 1, grid, ticks: {color: style.color, maxTicksLimit: 6, callback: y => y + ' ' + unit}}
                    },
                    plugins: {legend: {display: answers.length > 1, labels: {color: style.color}}, tooltip: {callbacks: {
                        title: items => items.length ? localTime(new Date(items[0].parsed.x), 'm') : '',
                        label: item => item.dataset.label + ' · ' + formatNumber(item.parsed.y) + ' ' + unit
                    }}}
                }
            });
        });
    };

    // the Performance tab: live, or a range of the past
    const range = document.getElementById('usage-range');
    if (range) {
        const box = document.getElementById(range.getAttribute('aria-controls')), live = document.getElementById('usage-live');
        range.onchange = () => {
            const past = range.value !== 'live';
            box.hidden = !past;
            if (live) live.hidden = past;  // none while a job holds the VM
            if (past) drawUsage(box, [box.dataset.usage], Number(range.value));
        };
        range.onchange();
    }
    // the comparison page
    const picker = document.getElementById('compare-vms');
    if (picker) new TomSelect(picker, {plugins: ['remove_button'], maxItems: Number(picker.dataset.max)});
    const page = document.getElementById('compare');
    if (page) drawUsage(page, [...page.querySelectorAll('[data-url]')].map(el => el.dataset.url), Number(page.dataset.hours));
})();
