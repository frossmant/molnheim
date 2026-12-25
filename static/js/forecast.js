// The charts of the resource forecast: each day's mean, the line it leads along with the band most days stay in, and the limit.
for (const canvas of document.querySelectorAll('canvas[data-forecast]')) (() => {
    const data = JSON.parse(document.getElementById(canvas.dataset.forecast).textContent);
    if (!data.past.length) { canvas.closest('.forecast-chart').hidden = true; return; }
    const style = getComputedStyle(document.body), colour = style.getPropertyValue('--bs-primary').trim(), muted = style.getPropertyValue('--bs-secondary-color').trim();
    const wash = `color-mix(in srgb, ${colour} 16%, transparent)`;
    const sizes = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'];
    const say = value => {
        if (data.unit === '%') return formatPercent(value);
        if (data.unit === 'cores' || data.unit === 'MB/s' || data.unit === 'ms') return formatNumber(value) + (data.unit === 'cores' ? '' : ' ' + data.unit);
        if (data.unit !== 'bytes') return value >= 1000 ? formatNumber(value / 1000) + ' Gbit/s' : value >= 1 || !value ? formatNumber(value) + ' Mbit/s' : formatNumber(value * 1000) + ' kbit/s';
        let step = 0;
        while (value >= 1024 && step < sizes.length - 1) { value /= 1024; step++; }
        return formatNumber(value) + ' ' + sizes[step];
    };
    const points = rows => rows.map(([x, y]) => ({x, y}));
    const line = (label, rows, more) => ({label, data: points(rows), borderColor: colour, backgroundColor: colour, borderWidth: 2, pointRadius: 0, pointHitRadius: 8, ...more});
    const sets = [line(canvas.dataset.past, data.past, {pointRadius: data.past.length < 15 ? 3 : 0})];
    if (data.ahead.length) sets.push(
        line(canvas.dataset.ahead, [data.past.at(-1), ...data.ahead.filter(row => row[0] > data.past.at(-1)[0])], {borderDash: [6, 5]}),
        line('', data.low, {borderWidth: 0, inner: true}),
        line(canvas.dataset.band, data.high, {borderWidth: 0, fill: '-1', backgroundColor: wash, band: true}));
    const last = (data.ahead.at(-1) || data.past.at(-1))[0];
    const tallest = Math.max(...data.past.map(row => row[1]), ...data.high.map(row => row[1]), 0);
    // a limit far above everything would press the line to the bottom: the table tells it
    if (data.limit && (data.unit === '%' || tallest > data.limit / 4)) sets.push(line(canvas.dataset.limit, [[data.past[0][0], data.limit], [last, data.limit]], {borderColor: muted, backgroundColor: muted, borderWidth: 1.5, borderDash: [2, 4]}));
    new Chart(canvas, {type: 'line', data: {datasets: sets}, options: {
        animation: false, maintainAspectRatio: false, interaction: {mode: 'nearest', axis: 'x', intersect: false},
        scales: {
            x: {type: 'linear', min: data.past[0][0], max: last, ticks: {maxRotation: 0, maxTicksLimit: 8, callback: x => localTime(new Date(x), 'm').slice(0, 10)}, grid: {display: false}},
            y: {min: 0, max: data.unit === '%' ? 100 : undefined, ticks: {maxTicksLimit: 6, callback: say}}
        },
        plugins: {
            legend: {position: 'bottom', labels: {boxWidth: 18, boxHeight: 2, filter: item => item.text}},
            tooltip: {filter: item => !item.dataset.inner, callbacks: {
                title: items => items.length ? localTime(new Date(items[0].parsed.x), 'm').slice(0, 10) : '',
                label: item => item.dataset.label + ' · ' + (item.dataset.band ? say(data.low[item.dataIndex][1]) + ' – ' : '') + say(item.parsed.y)
            }}
        }
    }});
})();
