// A moving minute of actual observations. Never bridge a failed or paused poll.
(() => {
    const interval = 5000;
    function totalRate(rows) {
        const values = rows.flatMap(row => row.data);
        return values.length && values.every(Number.isFinite) ? values.reduce((a, b) => a + b, 0) : null;
    }

    function trend(points, now, value, fixedScale) {
        while (points.length && now - points[0].time > 60000) points.shift();
        points.push({time: now, value});
        const values = points.map(p => p.value).filter(Number.isFinite);
        const peak = values.length ? Math.max(...values) : null;
        const scale = fixedScale || peak || 1;
        let path = '', previous = null;
        for (const point of points) {
            if (!Number.isFinite(point.value)) {
                previous = null;
                continue;
            }
            const x = (239 - (now - point.time) * 238 / 60000).toFixed(1);
            const y = (50 - 48 * Math.min(1, Math.max(0, point.value / scale))).toFixed(1);
            // A zero-length round stroke marks the first sample, even in isolation.
            path += previous && point.time - previous.time < interval * 2 ? 'L' + x + ' ' + y : 'M' + x + ' ' + y + 'l0 0';
            previous = point;
        }
        return {path, peak};
    }

    if (typeof module !== 'undefined') {
        module.exports = {trend, totalRate};
        return;
    }
    const pane = document.getElementById('graphics');
    const overview = document.getElementById('overview-tab');
    const meters = document.getElementById('vm-meters');
    if (!pane || !overview || !meters) return;
    const status = meters.querySelector('[data-sample-status]');
    const units = {cpu: '%', ram: ' MiB', network: ' Mbit/s', disk: ' MB/s'};
    const series = {cpu: [], ram: [], network: [], disk: []};
    let sample;
    function draw(readings, message, memory = {}) {
        const guest = meters.querySelector('[data-guest-ram]');
        guest.hidden = !(memory.guest_total > 0 && Number.isFinite(memory.guest_used));
        guest.querySelector('span').textContent = guest.hidden ? '' :
            formatNumber(Math.round(memory.guest_used / 1024)) + ' / ' +
            formatNumber(Math.round(memory.guest_total / 1024)) + units.ram;
        const now = performance.now();
        for (const [key, unit] of Object.entries(units)) {
            const card = meters.querySelector('[data-meter=' + key + ']');
            const value = readings[key];
            const cpu = key === 'cpu';
            const {path, peak} = trend(series[key], now, value, cpu ? 100 : null);
            const display = n => Number.isFinite(n) ? (n > 0 && n < 0.1 ? '<' + formatNumber(0.1) : formatNumber(n)) + unit : '—';
            card.querySelector('strong').textContent = key === 'ram' && readings.assigned > 0
                ? (Number.isFinite(value) ? formatNumber(value) : '—') + ' / ' + display(readings.assigned)
                : display(value);
            card.querySelector('.vm-trend').setAttribute('d', path);
            card.querySelector('[data-reference]').textContent = cpu ? '0–100%' : display(peak);
        }
        if (status.textContent !== message) status.textContent = message;
    }
    const monitor = pollWhileVisible(interval, () => $.ajax({
        url: pane.dataset.url, dataType: 'json', data: sample ? {sample} : {}, timeout: 10000
    }).fail(() => {
        sample = null;
        draw({}, meters.dataset.failed);
    }), data => {
        sample = data.sample;
        const readings = {
            cpu: data.cpudata,
            assigned: data.memdata.total > 0 ? Math.round(data.memdata.total / 1024) : null,
            ram: data.memdata.used > 0 ? Math.round(data.memdata.used / 1024) : null,
            network: totalRate(data.netdata),
            disk: totalRate(data.blkdata)
        };
        draw(readings, Object.values(readings).some(Number.isFinite) ? '' : meters.dataset.waiting, data.memdata);
    }, 0);
    function pause() {
        sample = null;
        draw({}, meters.dataset.waiting);
    }
    overview.addEventListener('hidden.bs.tab', () => { monitor.stop(); pause(); });
    overview.addEventListener('shown.bs.tab', () => { sample = null; monitor.start(); });
    document.addEventListener('visibilitychange', () => {
        if (document.hidden) pause();
    });
})();
