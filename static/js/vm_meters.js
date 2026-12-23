(() => {
    const pane = document.getElementById('graphics');
    const overview = document.getElementById('overview-tab');
    const meters = document.getElementById('vm-meters');
    if (overview && meters) {
        let sample;
        const peaks = {network: 0, disk: 0};
        function show(key, value, unit, max = 100) {
            const card = meters.querySelector('[data-meter=' + key + ']');
            card.querySelector('strong').textContent = value == null ? '—' : formatNumber(value) + unit;
            card.querySelector('.progress-bar').style.width = (max && value != null ? Math.min(100, 100 * value / max) : 0) + '%';
        }
        function rate(key, rows, unit) {
            const values = rows.flatMap(row => row.data);
            const total = values.length && values.every(Number.isFinite) ? values.reduce((a,b) => a+b, 0) : null;
            peaks[key] = Math.max(peaks[key], total || 0);
            show(key, total, unit, peaks[key]);
            meters.querySelector('[data-meter=' + key + ']').title = 'Peak · ' + formatNumber(peaks[key]) + unit;
        }
        const monitor = pollWhileVisible(5000, () => $.getJSON(pane.dataset.url, sample ? {sample} : {})
            .fail(() => {
                sample = null;
                for (const key of ['cpu','ram','network','disk']) show(key, null, '');
            }), data => {
                sample = data.sample;
                show('cpu', data.cpudata, '%');
                show('ram', data.memdata.total ? Math.round(data.memdata.used / 1024) : null, ' MiB', data.memdata.total / 1024);
                rate('network', data.netdata, ' Mbit/s');
                rate('disk', data.blkdata, ' MB/s');
            }, 0);
        overview.addEventListener('hidden.bs.tab', monitor.stop);
        overview.addEventListener('shown.bs.tab', () => { sample = null; monitor.start(); });
    }
})();
