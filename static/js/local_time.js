// Times are the reader's own, in 24 hours: a <time data-local> of the page (the
// template filter "when") shows the browser's time zone, and UTC on hover.
// One to the minute is said as shortly as it can be (saidTime), whole on hover.
// A field with data-utc="name" takes a time of the reader's; the hidden input of
// that name in its form is sent with it in UTC.
function localTime(date, precision) {
    function two(number) { return String(number).padStart(2, "0"); }
    var day = date.getFullYear() + "-" + two(date.getMonth() + 1) + "-" + two(date.getDate());
    var time = two(date.getHours()) + ":" + two(date.getMinutes());
    if (precision === "s" || precision === "t") {
        time += ":" + two(date.getSeconds());
    }
    return precision === "t" ? time : day + " " + time;
}

// A time to the minute as it is said: the clock alone today, "yesterday" or "tomorrow" before it, else with the date.
function saidTime(date, now, names) {
    const [day, clock] = localTime(date, "m").split(" ");
    for (const [away, name] of [[0, ""], [-1, names.yesterday], [1, names.tomorrow]]) {
        // by the calendar: a day the clocks change on has 23 or 25 hours
        if (day === localTime(new Date(now.getFullYear(), now.getMonth(), now.getDate() + away), "m").split(" ")[0]) return away ? [name, clock] : [clock];
    }
    return [day, clock];
}

// again: also those shown already, as the day has changed
function showLocalTimes(root, names, again) {
    root.querySelectorAll(again ? "time[data-local], time[data-said]" : "time[data-local]").forEach(function (node) {
        var date = new Date(node.getAttribute("datetime"));
        if (!isNaN(date)) {
            const said = node.dataset.said || node.dataset.local === "m";
            const parts = said ? saidTime(date, new Date(), names) : localTime(date, node.dataset.local).split(" ");
            node.replaceChildren();
            parts.forEach(function (part, index) {
                var span = node.ownerDocument.createElement("span");
                span.className = "text-nowrap";
                span.textContent = part;
                node.append(index ? " " : "", span);
            });
            if (said && !node.dataset.said) {
                node.title = localTime(date, "s") + " · " + node.title;  // whole, and in UTC
                node.dataset.said = "1";
            }
            node.removeAttribute("data-local");
        }
    });
}

function utcOf(value) {
    // a datetime-local value has no zone: the browser reads it in its own
    var date = new Date(value);
    return isNaN(date) ? "" : date.toISOString().slice(0, 16);
}

function restartFields(date, clock, now) {
    [date.value, clock.value] = localTime(now, "m").split(" ");
    date.min = date.value;
}

if (typeof module !== "undefined") {
    module.exports = {localTime: localTime, saidTime: saidTime, showLocalTimes: showLocalTimes, utcOf: utcOf, restartFields: restartFields};
} else {
    const names = document.currentScript.dataset;
    showLocalTimes(document, names);
    let today = new Date().getDate();
    setInterval(() => {
        if (today !== new Date().getDate()) {
            today = new Date().getDate();
            showLocalTimes(document, names, true);
        }
    }, 30000);
    const restart = document.getElementById("restart-due");
    if (restart) {
        const clock = document.getElementById("restart-clock");
        const form = restart.form;
        document.getElementById("restart-zone").textContent = Intl.DateTimeFormat().resolvedOptions().timeZone;
        restart.closest(".dropdown").addEventListener("show.bs.dropdown", () => {
            restartFields(restart, clock, new Date());
        });
        form.addEventListener("submit", () => {
            const local = restart.value + "T" + clock.value;
            // Do not silently schedule an hour later across the spring DST gap.
            form.elements.due.value = localTime(new Date(local), "m") === local.replace("T", " ") ? utcOf(local) : "";
        }, true);
    }
    // parts of pages that polls and dialogs put in later
    new MutationObserver(function (changes) {
        if (changes.some(function (change) { return change.addedNodes.length; })) {
            showLocalTimes(document, names);
        }
    }).observe(document.body, {childList: true, subtree: true});
    document.addEventListener("submit", function (event) {
        event.target.querySelectorAll("[data-utc]").forEach(function (input) {
            event.target.elements[input.dataset.utc].value = utcOf(input.value);
        });
    }, true);
}
