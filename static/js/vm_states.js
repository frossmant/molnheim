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

function followVmStates(url, rendered, summary, settings = {}) {
    const interval = (Number(settings.state) || 5) * 1000;
    const fleetInterval = (Number(settings.fleet) || 30) * 1000;
    let nextFleet = Date.now() + fleetInterval;
    function request() {
        const refresh = summary && Date.now() >= nextFleet;
        return panelFetch(refresh ? url + (url.includes("?") ? "&" : "?") + "fleet=1" : url).then(response => response.json());
    }
    var last = vmStatesKey(rendered);
    return pollWhileVisible(interval, request, function (data) {
        if (summary && data.fleet) {
            nextFleet = Date.now() + fleetInterval;
            if (!summary.contains(document.activeElement)) {
                const doc = new DOMParser().parseFromString(data.fleet, "text/html");
                const card = doc.querySelector("body > .fleet-grid");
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
