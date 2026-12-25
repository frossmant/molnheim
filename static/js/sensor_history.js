// A sensor's last week (computes/sensors.py), with its limit.
(() => {
    const box = document.getElementById('sensor-history');
    const {unit, name, limit, limitText} = box.dataset, notice = box.querySelector('[data-notice]');
    async function draw() {
        const address = new URL(location.href);
        address.searchParams.set('fragment', 'points');
        panelFeedback.loading(notice);
        let points;
        try {
            points = (await (await panelFetch(address, AbortSignal.timeout(30000))).json()).points;
        } catch {
            return void panelFeedback.failed(notice, draw);
        }
        panelFeedback.clear(notice);
        const data = [], style = getComputedStyle(box), colour = key => style.getPropertyValue(key).trim();
        for (const [x, y] of points) {
            if (data.length && x - data.at(-1).x > 1800000) data.push({x: data.at(-1).x + 1, y: null});  // nothing was read
            data.push({x, y});
        }
        const now = Date.now(), start = Math.max(now - 7 * 86400000, points.length ? points[0][0] - 60000 : 0);
        const lines = [{label: name, data, borderColor: colour('--bs-primary'), backgroundColor: colour('--bs-primary'), borderWidth: 2, pointRadius: data.length < 3 ? 3 : 0}];
        if (limit) lines.push({label: limitText, data: [{x: start, y: Number(limit)}, {x: now, y: Number(limit)}],
            borderColor: colour('--bs-warning'), backgroundColor: colour('--bs-warning'), borderDash: [6, 4], borderWidth: 1.5, pointRadius: 0});
        const grid = {color: colour('--bs-border-color')};
        new Chart(box.querySelector('canvas'), {
            type: 'line', data: {datasets: lines},
            options: {
                animation: false, maintainAspectRatio: false, interaction: {mode: 'nearest', axis: 'x', intersect: false},
                scales: {
                    x: {type: 'linear', min: start, max: now, grid, ticks: {maxRotation: 0, maxTicksLimit: 7, callback: x => {
                        const [date, clock] = localTime(new Date(x), 'm').split(' ');
                        return now - start > 172800000 ? date.slice(5) : clock;
                    }}},
                    y: {grace: '10%', grid, ticks: {maxTicksLimit: 6, callback: y => formatNumber(y) + ' ' + unit}}
                },
                plugins: {tooltip: {callbacks: {
                    title: items => items.length ? localTime(new Date(items[0].parsed.x), 'm') : '',
                    label: item => item.dataset.label + ' · ' + formatNumber(item.parsed.y) + ' ' + unit
                }}}
            }
        });
    }
    draw();
})();
