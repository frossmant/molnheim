// A VM list follows libvirt: it polls the states of its VMs (instances:states)
// at once, then at the configured interval, and reloads when an answer differs
// from the states the page was rendered with, then from the answer before: a
// VM started or stopped, made, removed or renamed outside the page included.
// The page in use or the job panel showing something: it waits for the next
// answer. poll.js gives the polling.
function vmStatesKey(states) {
    return Object.keys(states).sort().map(function (id) {
        var host = states[id];
        return id + ":" + (host.ok ? Object.keys(host.vms).sort().map(function (uuid) {
            return uuid + "=" + host.vms[uuid].join("/");
        }).join(",") : "unreadable");
    }).join(";");
}

// the CPU, memory and disk columns: each VM's last reading (instances/usage_cells.html)
function showUsage(usage) {
    document.querySelectorAll("[data-usage]").forEach(function (cell) {
        const text = cell.querySelector("[data-text]"), bar = cell.querySelector(".vm-meter-bar"), more = cell.querySelector("[data-more]"), now = usage[cell.dataset.vm], kind = cell.dataset.usage;
        if (!text || !now || now[kind] === null) return;
        cell.dataset.sort = now[kind];
        text.textContent = now[kind + "_text"];
        text.title = now[kind + "_note"] || "";
        if (more) more.textContent = now[kind + "_more"] || "";
        if (!bar) return;  // a rate has no whole to be a share of
        bar.hidden = false;
        bar.firstElementChild.style.width = now[kind] + "%";
        cell.classList.toggle("vm-meter-high", now[kind] >= 90);
    });
}

// a VM's job under its name (instance_name_cell.html): what it does, and how far it is
function showWorking(working) {
    document.querySelectorAll("[data-working]").forEach(function (line) {
        const job = working[line.dataset.working];
        line.hidden = !job;
        if (!job) return;
        const known = Number.isFinite(job.percent);
        line.firstElementChild.textContent = job.label + (known ? " · " + job.percent + "%" : "");
        if (known) line.lastElementChild.value = job.percent;
        else line.lastElementChild.removeAttribute("value");
    });
}

function followVmStates(url, rendered, summary, settings = {}) {
    const interval = (Number(settings.state) || 5) * 1000;
    const fleetInterval = (Number(settings.fleet) || 30) * 1000;
    let nextFleet = Date.now() + fleetInterval;
    function request() {
        const refresh = Date.now() >= nextFleet;
        const more = "fleet=1" + (summary && summary.dataset.line === undefined ? "" : "&line=1");
        return panelFetch(refresh ? url + (url.includes("?") ? "&" : "?") + more : url).then(response => response.json());
    }
    var last = vmStatesKey(rendered);
    return pollWhileVisible(interval, request, function (data) {
        if (data.usage) {
            nextFleet = Date.now() + fleetInterval;
            showUsage(data.usage);
            showWorking(data.working || {});
            // a job's line moves on sooner
            if (Object.keys(data.working || {}).length) nextFleet = Date.now() + Math.min(10000, fleetInterval);
        }
        if (summary && data.fleet) {
            if (!summary.contains(document.activeElement)) {
                const doc = new DOMParser().parseFromString(data.fleet, "text/html");
                const card = doc.body.querySelector(":scope > .fleet-grid, :scope > .fleet-line");
                if (card) summary.replaceChildren(card);
            }
        }
        var key = vmStatesKey(data.computes);
        if (key !== last) {
            if (!pageInUse() && !window.backgroundJobRunning) {
                window.location.reload();
            }
            return; // in use: the change stays against the answer before
        }
        last = key;
    }, 0);
}
