// Read CPU and capacity for one host at a time.
const addInstance = document.getElementById("AddInstance");
let queue = [], reading = 0;

// a percentage as the page's language writes it: 13% in English, %13 in Turkish
const percentFormat = new Intl.NumberFormat(document.documentElement.lang || undefined, {style: "percent"});

function setCpuUsage(cell, percent, text) {
    const meter = cell.querySelector(".progress");
    cell.querySelector(".progress-bar").style.width = (percent || 0) + "%";
    if (percent === null) {
        meter.removeAttribute("aria-valuenow");
    } else {
        meter.setAttribute("aria-valuenow", percent);
    }
    cell.querySelector(".cpu-usage-value").textContent = text;
}

// data: the answer, or null when the read failed
function show(element, data) {
    if (element.classList.contains("compute-capacity")) {
        element.textContent = data === null ? "" : data.trim();
        return;
    }
    const usage = data !== null && typeof data.cpudata === "number" ? Math.round(data.cpudata) : null;
    setCpuUsage(element, usage, usage === null ? "—" : percentFormat.format(usage / 100));
}

function readNext() {
    while (reading < 2 && queue.length) {
        const element = queue.shift();
        reading++;
        $.get(element.dataset.url)
            .done((data) => { show(element, data); })
            .fail(() => { show(element, null); })
            .always(() => { reading--; readNext(); });
    }
}

addInstance.onchange = () => {
    addInstance.querySelector('button').disabled = !addInstance.elements.host.value;
};
addInstance.onsubmit = event => {
    event.preventDefault();
    location.assign(addInstance.elements.host.value);
};
addInstance.querySelectorAll(".cpu-usage").forEach(cell => setCpuUsage(cell, null, "…"));
queue = Array.from(addInstance.querySelectorAll(".cpu-usage, .compute-capacity"));
readNext();
