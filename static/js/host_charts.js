// Live charts and the host list share the signed CPU sample returned by the host API.
function drawHostCharts(temperatureOnly = false) {
    const group = document.querySelector('.host-charts');
    if (!group) return;
    let interval = Number(document.querySelector('#host-filters [name=refresh]')?.value || 5) * 1000;
    const stops = [];
    if (!temperatureOnly) group.stopPolling = () => stops.splice(0).forEach(stop => stop());
    const start = Number(group.dataset.start);
    const duration = Number(group.dataset.hours) * 3600000;
    const hosts = new Map();
    for (const section of group.querySelectorAll('[data-metric]')) {
        const metric = section.dataset.metric;
        if (temperatureOnly && metric !== 'temperature') continue;
        const live = group.hasAttribute('data-live') && metric !== 'temperature';
        const io = metric === 'disk_io';
        const unit = metric === 'temperature' ? '°C' : io ? ' MB/s' : '%';
        const rows = [...section.querySelectorAll('.host-key')];
        const datasets = rows.map(row => {
            const color = getComputedStyle(row, '::before').backgroundColor;
            const data = [];
            if (row.dataset.segments) {
                for (const segment of row.dataset.segments.split(';')) {
                    if (data.length) data.push({x:data.at(-1).x + 1, y:null});
                    for (const pair of segment.split(' ')) {
                        const [x, y] = pair.split(',').map(Number);
                        data.push({x:start + duration * x / 600, y:(100 - y) * (metric === 'temperature' ? 1.5 : 1)});
                    }
                }
            }
            return {label:row.querySelector('a').textContent, data, borderColor:color,
                backgroundColor:color, borderWidth:2, pointRadius:data.length > 30 ? 0 : 2};
        });
        const format = new Intl.DateTimeFormat(document.documentElement.lang || undefined,
            duration > 86400000 ? {day:'numeric', month:'short'} : {hour:'2-digit', minute:'2-digit', hourCycle:'h23'});
        const stamp = {format:time => localTime(new Date(time), duration <= 3600000 ? 's' : 'm')};
        const number = new Intl.NumberFormat(undefined, {maximumFractionDigits:1});
        function range(row, series) {
            const values = series.map(point => point.y).filter(Number.isFinite);
            const label = row.querySelector('[data-range]');
            if (label) label.textContent = values.length > 1 ?
                '↓ ' + number.format(Math.min(...values)) + unit + '  ↑ ' + number.format(Math.max(...values)) + unit : '';
        }
        rows.forEach((row, i) => range(row, datasets[i].data));
        const style = getComputedStyle(section);
        const grid = {color:style.getPropertyValue('--bs-border-color')};
        const chart = new Chart(section.querySelector('canvas'), {
            type:'line', data:{datasets}, options:{
                animation:false, maintainAspectRatio:false, color:style.color,
                interaction:{mode:'nearest', axis:'x', intersect:false},
                scales:{
                    x:{type:'linear', grid, min:start, max:start + duration,
                        ticks:{color:style.color, maxRotation:0, maxTicksLimit:10, callback:x => format.format(x)}},
                    y:{min:0, max:io ? undefined : metric === 'temperature' ? 150 : 100, suggestedMax:io ? 1 : undefined, grid,
                        ticks:{color:style.color, maxTicksLimit:6, callback:y => y + unit}}
                },
                plugins:{legend:{display:false}, tooltip:{callbacks:{
                    title:items => stamp.format(items[0].parsed.x),
                    label:item => item.dataset.label + ' · ' + number.format(item.parsed.y) + unit
                }}}
            }
        });
        const scale = section.querySelector('[data-scale]');
        if (scale) scale.onclick = () => {
            const auto = scale.getAttribute('aria-pressed') !== 'true';
            scale.setAttribute('aria-pressed', String(auto));
            scale.classList.toggle('active', auto);
            try { sessionStorage.setItem('molnheim.chart.auto.' + metric, String(auto)); } catch {}
            const axis = chart.options.scales.y;
            axis.max = auto ? undefined : (metric === 'temperature' ? 150 : 100);
            axis.suggestedMax = 5;
            chart.update('none');
        };
        try {
            if (scale && sessionStorage.getItem('molnheim.chart.auto.' + metric) === 'true') scale.click();
        } catch {}
        if (live) rows.forEach((row, i) => {
            // the host's card shows the same reading as its graph
            const card = document.querySelector('.host-card input[value="' + row.dataset.id + '"]')?.closest('.host-card');
            if (!hosts.has(row.dataset.url)) hosts.set(row.dataset.url, []);
            hosts.get(row.dataset.url).push((values, time) => {
                const value = values[metric];
                const series = datasets[i].data;
                while (series.length && series[0].x < time - duration) series.shift();
                // Keep the latest live reading in each time bucket, even on a year-long chart.
                const bucket = Math.max(interval, duration / 1200);
                const previous = series.at(-1);
                if (previous && Math.floor(previous.x / bucket) === Math.floor(time / bucket)) series.pop();
                series.push({x:time, y:value});
                range(row, series);
                datasets[i].pointRadius = series.length > 30 ? 0 : 2;
                hostReading(row, value, values.failed, unit);
                const now = card?.querySelector('[data-now="' + metric + '"]');
                if (now && !values.failed) {
                    now.textContent = value == null ? '—' : number.format(value) + unit;
                    // disk I/O has no known limit: its meter is full at the highest of the day
                    const peak = io ? Math.max(Number(now.dataset.peak) || 0, value || 0) : 100;
                    if (io) now.dataset.peak = peak;
                    const size = now.dataset.ram / 2 ** 30;
                    if (size && value != null) now.nextElementSibling.textContent = [size * value / 100, size].map(n => number.format(n) + '\u00a0GiB').join(' / ');
                    const bar = now.closest('.level-meter').querySelector('.progress-bar');
                    bar.style.width = (peak ? Math.min(100, 100 * (value || 0) / peak) : 0) + '%';
                }
                chart.options.scales.x.min = time - duration;
                chart.options.scales.x.max = time;
                chart.update('none');
            });
        });
    }
    if (temperatureOnly) return;
    group.setRefresh = milliseconds => {
        group.stopPolling();
        interval = milliseconds;
        for (const [url, writers] of hosts) stops.push(watchHost(url, group, values => {
            const time = Date.now();
            for (const write of writers) write(values, time);
        }, 'disk_io', interval));
    };
    group.setRefresh(interval);
}

function hostReading(row, value, failed, unit = '%') {
    const label = row.querySelector('strong');
    label.classList.toggle('text-warning-emphasis', failed);
    label.textContent = failed ? panelFeedback.unavailable : value == null ? '—' : value + unit;
}

function watchHost(path, element, draw, detail, interval = 5000) {
    let token, ioToken, pending = false, stopped = false;
    async function read() {
        if (pending || document.hidden || !element.getClientRects().length || window.sessionEnded) return;
        pending = true;
        const url = new URL(path, location.href);
        if (token) url.searchParams.set('cpu_sample', token);
        if (detail && (!token || detail === 'disk_io')) url.searchParams.set(detail, '1');
        if (ioToken) url.searchParams.set('io_sample', ioToken);
        let data;
        try {
            const response = await panelFetch(url, AbortSignal.timeout(15000));
            if (response.ok && !response.redirected) data = await response.json();
        } catch { /* Leave a gap when the host cannot answer. */ }
        finally { pending = false; }
        if (stopped || !element.isConnected) return;
        token = data?.cpu_sample;
        ioToken = data?.io_sample;
        const percent = n => Number.isFinite(n) ? Math.round(n * 10) / 10 : null;
        draw({failed: !data, cpu:percent(data?.cpudata), memory:percent(data?.memdata?.percent),
            disk_io:percent(data?.disk_io)});
    }
    read();
    const timer = setInterval(read, interval);
    return () => { stopped = true; clearInterval(timer); };
}

drawHostCharts();
for (const meter of document.querySelectorAll('[data-meter]')) {
    watchHost(meter.dataset.meter, meter, ({cpu, failed}) => {
        hostReading(meter, cpu, failed);
        meter.querySelector('.progress-bar').style.width = (cpu ?? 0) + '%';
    });
}
