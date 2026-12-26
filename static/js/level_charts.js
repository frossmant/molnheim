// The graphs of an organization, site or cluster on the dashboard: CPU, memory and disk I/O of the last day, storage of the
// last days (instances/levels.py). The axis ends at a round number above the peak, so that little use has a shape too.
// Beside others, a part's graphs are folded behind its button (molnheim.css), unless a host of it is in trouble. On a phone these are
// folded too. What the reader opens or folds stays so, in this browser.
const levelKey = 'molnheim.graphs';
let openLevels = {};
try { openLevels = JSON.parse(localStorage.getItem(levelKey)) || {}; } catch {}
const levelOpen = row => openLevels[row.dataset.level] ?? (row.hasAttribute('data-trouble') && matchMedia('(min-width:768px)').matches);
function foldLevels(root) {
    for (const row of root.querySelectorAll('[data-level]')) {
        const button = row.querySelector('.level-toggle');
        if (!button) continue;
        row.classList.toggle('graphs-open', levelOpen(row));
        button.setAttribute('aria-expanded', String(levelOpen(row)));
    }
}
document.addEventListener('click', event => {
    const row = event.target.closest('.level-toggle')?.closest('[data-level]');
    if (!row) return;
    openLevels[row.dataset.level] = !levelOpen(row);
    try { localStorage.setItem(levelKey, JSON.stringify(openLevels)); } catch {}
    foldLevels(document);
});

function drawLevelCharts(root = document) {
    foldLevels(root);
    for (const canvas of root.querySelectorAll('canvas[data-level-points]')) {
        if (Chart.getChart(canvas)) continue;
        const points = JSON.parse(canvas.dataset.levelPoints);
        const days = canvas.dataset.metric === 'storage';
        const span = days ? Number(canvas.dataset.days) : 1;
        const gap = days ? 3 * 86400000 : 45 * 60000;
        const data = [];
        for (const [x, y] of points) {
            if (data.length && x - data.at(-1).x > gap) data.push({x: data.at(-1).x + 1, y: null});
            data.push({x, y});
        }
        const peak = Math.max(0, ...points.map(point => point[1]));
        const io = canvas.dataset.metric === 'disk_io';  // MB/s, without a known limit
        const step = 10 ** Math.floor(Math.log10(peak || 1));
        const max = io ? [1, 2, 5, 10, 20].map(n => n * step).find(limit => peak <= limit * .9)
            : [10, 20, 50, 100].find(limit => peak <= limit * .9) || 100;
        const style = getComputedStyle(canvas.parentElement);
        const line = style.getPropertyValue('--bs-primary').trim();
        const muted = style.getPropertyValue('--bs-secondary-color').trim();
        const now = Date.now(), marks = [];
        // every sixth hour, or every third part of the days, of the reader's own clock
        const mark = new Date(now);
        mark.setHours(days ? 12 : Math.floor(mark.getHours() / 6) * 6, 0, 0, 0);
        while (mark.getTime() > now - span * 86400000) {
            if (mark.getTime() <= now) marks.unshift(mark.getTime());
            if (days) mark.setDate(mark.getDate() - Math.round(span / 3)); else mark.setHours(mark.getHours() - 6);
        }
        const lang = document.documentElement.lang || undefined;
        const amount = new Intl.NumberFormat(lang, {maximumFractionDigits: 1});
        const shown = io ? y => amount.format(y) + ' MB/s' : formatPercent;
        const tick = new Intl.DateTimeFormat(lang, days ? {day: 'numeric', month: 'short'} : {hour: '2-digit', minute: '2-digit', hourCycle: 'h23'});
        new Chart(canvas, {
            type: 'line',
            data: {datasets: [{data, borderColor: line, backgroundColor: 'color-mix(in srgb, ' + line + ' 14%, transparent)', fill: true,
                borderWidth: 2, tension: .25, pointRadius: points.length < 3 ? 4 : 0, pointHoverRadius: 4, pointBackgroundColor: line}]},
            options: {
                animation: false, maintainAspectRatio: false,
                interaction: {mode: 'nearest', axis: 'x', intersect: false},
                scales: {
                    x: {type: 'linear', min: now - span * 86400000, max: now, grid: {display: false},
                        ticks: {color: muted, maxRotation: 0, callback: x => tick.format(x)},
                        afterBuildTicks: axis => { axis.ticks = marks.map(value => ({value})); }},
                    y: {min: 0, max, border: {display: false}, grid: {color: style.getPropertyValue('--bs-border-color').trim()},
                        ticks: {color: muted, stepSize: max / 2, callback: y => io ? amount.format(y) : formatPercent(y)}}  // the unit of MB/s is beside the title
                },
                plugins: {legend: {display: false}, tooltip: {displayColors: false, callbacks: {
                    title: items => items.length ? (days ? tick.format(items[0].parsed.x) : localTime(new Date(items[0].parsed.x), 'm')) : '',
                    label: item => shown(item.parsed.y)
                }}}
            }
        });
    }
}
drawLevelCharts();
