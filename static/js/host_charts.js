// Live charts and the host list share the signed CPU sample returned by the host API.
function drawHostCharts() {
    const group = document.querySelector('.host-charts');
    if (!group) return;
    const interval = Number(document.querySelector('#host-filters [name=refresh]')?.value || 5) * 1000;
    const stops = [];
    group.stopPolling = () => stops.forEach(stop => stop());
    const start = Number(group.dataset.start);
    const duration = Number(group.dataset.hours) * 3600000;
    const hosts = new Map();
    for (const section of group.querySelectorAll('[data-metric]')) {
        const metric = section.dataset.metric;
        const live = group.hasAttribute('data-live') && metric !== 'temperature';
        const unit = metric === 'temperature' ? '°C' : '%';
        const rows = [...section.querySelectorAll('.host-key')];
        const datasets = rows.map(row => {
            const color = getComputedStyle(row, '::before').backgroundColor;
            const data = [];
            if (!live && row.dataset.segments) {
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
        // Keep the right edge at now, but skip empty history before the first sample.
        const first = datasets.reduce((x, series) => Math.min(x, series.data[0]?.x ?? x), start + duration);
        const left = first === start + duration ? start : Math.min(first, start + duration - 600000);
        const format = new Intl.DateTimeFormat(document.documentElement.lang || undefined, live
            ? {timeStyle:'medium'} : start + duration - left > 86400000 ? {day:'numeric', month:'short'} : {timeStyle:'short'});
        const style = getComputedStyle(section);
        const grid = {color:style.getPropertyValue('--bs-border-color')};
        const chart = new Chart(section.querySelector('canvas'), {
            type:'line', data:{datasets}, options:{
                animation:false, maintainAspectRatio:false, color:style.color,
                scales:{
                    x:{type:'linear', grid, ...(live ? {} : {min:left, max:start + duration}),
                        ticks:{color:style.color, maxRotation:0, maxTicksLimit:10, callback:x => format.format(x)}},
                    y:{min:0, max:metric === 'temperature' ? 150 : 100, grid,
                        ticks:{color:style.color, maxTicksLimit:6, callback:y => y + unit}}
                },
                plugins:{legend:{display:false}, tooltip:{callbacks:{
                    title:items => format.format(items[0].parsed.x),
                    label:item => item.dataset.label + ' · ' + item.parsed.y + unit
                }}}
            }
        });
        if (live) rows.forEach((row, i) => {
            if (!hosts.has(row.dataset.url)) hosts.set(row.dataset.url, []);
            row.querySelector('strong').textContent = '—';
            hosts.get(row.dataset.url).push((values, time) => {
                const value = values[metric];
                const series = datasets[i].data;
                series.push({x:time, y:value});
                if (series.length > 10) series.shift();
                row.querySelector('strong').textContent = value == null ? '—' : value + '%';
                chart.options.scales.x.min = time - 9 * interval;
                chart.options.scales.x.max = time;
                chart.update('none');
            });
        });
    }
    for (const [url, writers] of hosts) stops.push(watchHost(url, group, values => {
        const time = Date.now();
        for (const write of writers) write(values, time);
    }, 'storage', interval));
}

function watchHost(path, element, draw, detail, interval = 5000) {
    let token, pending = false;
    async function read() {
        if (pending || document.hidden || !element.getClientRects().length || window.sessionEnded) return;
        pending = true;
        const url = new URL(path, location.href);
        if (token) url.searchParams.set('cpu_sample', token);
        if (!token || detail === 'storage') url.searchParams.set(detail, '1');
        let data;
        try {
            const response = await fetch(url);
            if (response.ok && !response.redirected) data = await response.json();
        } catch { /* Leave a gap when the host cannot answer. */ }
        finally { pending = false; }
        if (!element.isConnected) return;
        token = data?.cpu_sample;
        const percent = n => Number.isFinite(n) ? Math.round(n * 10) / 10 : null;
        draw({cpu:percent(data?.cpudata), memory:percent(data?.memdata?.percent),
            storage:percent(data?.storage), topology:data?.topology});
    }
    read();
    const timer = setInterval(read, interval);
    return () => clearInterval(timer);
}

drawHostCharts();
for (const meter of document.querySelectorAll('[data-meter]')) {
    watchHost(meter.dataset.meter, meter, ({cpu, topology}) => {
        meter.querySelector('strong').textContent = cpu == null ? '—' : cpu + '%';
        meter.querySelector('.progress-bar').style.width = (cpu ?? 0) + '%';
        if (topology) {
            const [sockets, cores] = meter.querySelectorAll('span');
            sockets.textContent = topology.sockets ?? '—';
            cores.textContent = topology.cores ?? '—';
        }
    }, 'topology');
}
