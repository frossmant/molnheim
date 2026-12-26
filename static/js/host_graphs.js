// The host's CPU and memory charts (overview.html), polled every 5 s.
var state = document.getElementById("graph_state");
// the seconds each CPU point averages
var cpuWindows = [];
var cpuChart = lineChart(document.getElementById("cpuChart"), "%", [state.dataset.usage], {
    max: 100,
    span: 3600,
    tooltip: function (context, text) {
        var span = cpuWindows[context.dataIndex];
        return span ? text + ' (' + state.dataset.averageOver + ' ' + formatNumber(span) + ' s)' : text;
    },
});
var memChart = lineChart(document.getElementById("memChart"), "GiB", [state.dataset.usage], {span: 3600});
// the last hour, as the worker recorded it: [time, CPU %, memory %]
var recorded = JSON.parse(document.getElementById("host-load").textContent || "[]");
function addRecorded(chart, column, scale) {
    chart.timeLabels = chart.timeLabels || {};
    chart.data.datasets[0].data = recorded.map(function (reading) {
        chart.timeLabels[reading[0]] = localTime(new Date(reading[0] * 1000), "t");
        return {x: reading[0], y: reading[column] == null ? null : reading[column] * scale};
    });
    fitSpan(chart);
    chart.update();
}
addRecorded(cpuChart, 1, 1);
recorded.forEach(function () { cpuWindows.push(null); });
// in percent: drawn once the host's size is known
var memoryRecorded = Number(state.dataset.memory) > 0;
if (memoryRecorded) {
    memChart.options.scales.y.max = gb(state.dataset.memory);
    addRecorded(memChart, 2, gb(state.dataset.memory) / 100);
}
var cpuNow = document.getElementById("cpu_now");
var memNow = document.getElementById("mem_now");
var lastUpdate = "";  // none yet

// bytes in GiB (1024³), one decimal
function gb(bytes) {
    return Math.round(bytes / 107374182.4) / 10;
}

// a failed reading leaves the charts as they were: say since when
function stale() {
    state.textContent = lastUpdate ? state.dataset.stale.replace("%(time)s", lastUpdate) : state.dataset.never;
    state.classList.add("text-danger");
}

// the CPU sample of the previous answer: usage is taken since then
var cpuSample = null;
pollWhileVisible(5000, function () {
    // a host that keeps a reading waiting: the charts say they are not updated, and the next poll goes out
    return $.ajax({url: state.dataset.url, data: cpuSample ? {cpu_sample: cpuSample} : {}, dataType: "json",
                   timeout: 30000}).fail(stale);
}, function (data) {
    cpuSample = data.cpu_sample || null;
    cpuWindows.push(data.window);
    addPoint(cpuChart, data.timeline, [data.cpudata]);
    cpuWindows.splice(0, cpuWindows.length - cpuChart.data.datasets[0].data.length);
    // a host that could not be read gives no values: a gap, same axis
    if (data.memdata.total) {
        memChart.options.scales.y.max = gb(data.memdata.total);
        if (!memoryRecorded) {
            memoryRecorded = true;
            addRecorded(memChart, 2, gb(data.memdata.total) / 100);
        }
        addPoint(memChart, data.timeline, [gb(data.memdata.usage)]);
        memNow.textContent = formatNumber(gb(data.memdata.usage)) + " / " + formatNumber(gb(data.memdata.total)) + " GiB";
    } else {
        addPoint(memChart, data.timeline, [null]);
    }
    if (data.cpudata == null) {
        stale();
        return;
    }
    cpuNow.textContent = formatPercent(data.cpudata);
    // the reader's own time, as the charts' (charts.js)
    lastUpdate = typeof localTime === "function" ? localTime(new Date(), "t") : data.timeline;
    state.textContent = state.dataset.updated.replace("%(time)s", lastUpdate);
    state.classList.remove("text-danger");
}, 0);
