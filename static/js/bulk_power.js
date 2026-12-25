// The VM list's bulk action bar. Only the chosen VMs on screen count: one a
// filter or a collapsed host hides is neither counted nor sent, so a VM chosen
// before the filters changed is not powered unseen. "Choose the VMs shown"
// chooses or clears those on screen, and shows whether all, some or none are.
(function () {
    var form = document.getElementById("bulk-power");
    var shown = document.getElementById("bulk-power-shown");
    var count = document.getElementById("bulk-power-count");
    const selector = "input[name='vm'][form='bulk-power']";
    function onScreen() {
        return Array.prototype.filter.call(document.querySelectorAll(selector),
            function (box) { return box.getClientRects().length > 0; });
    }
    function update() {
        var boxes = onScreen();
        for (const box of document.querySelectorAll(selector + ":checked")) {
            if (!box.getClientRects().length) box.checked = false;
        }
        var chosen = boxes.filter(function (box) { return box.checked; }).length;
        const summary = document.getElementById("selection-size");
        if (summary && chosen) {
            let cpu = 0, kib = 0, unknown = 0;
            for (const box of boxes) {
                if (!box.checked) continue;
                if (!box.dataset.cpu || !box.dataset.kib) { unknown++; continue; }
                cpu += Number(box.dataset.cpu);
                kib += Number(box.dataset.kib);
            }
            const gib = (kib / 1048576).toLocaleString(undefined, {maximumFractionDigits: 2});
            summary.textContent = unknown === chosen ? unknown + " " + summary.dataset.unknown : cpu + " " + summary.dataset.cpu + " · " + gib + " GiB" +
                (unknown ? " · " + unknown + " " + summary.dataset.unknown : "");
        }
        if (summary && !chosen) summary.textContent = "";
        var tooMany = chosen > Number(count.dataset.max);  // the server takes at most that many
        form.querySelectorAll("button[name='action']").forEach(function (button) { button.disabled = tooMany || !!button.dataset.busy; });  // not one being sent (submit_busy.js)
        count.textContent = (tooMany ? count.dataset.tooMany : count.dataset.text).replace("%(count)s", chosen);
        count.classList.toggle("text-danger", tooMany);
        form.hidden = chosen === 0;
        shown.disabled = boxes.length === 0;
        shown.checked = boxes.length > 0 && chosen === boxes.length;
        shown.indeterminate = chosen > 0 && chosen < boxes.length;
    }
    document.getElementById("bulk-power-clear").addEventListener("click", function () {
        document.querySelectorAll(selector).forEach(function (box) { box.checked = false; });
        update();
    });
    // a menu of the bar opens on its text box
    form.addEventListener("shown.bs.dropdown", function (event) {
        event.target.parentElement.querySelector("input[type='text'], .dropdown-menu select, .dropdown-menu button")?.focus();
    });
    shown.addEventListener("change", function () {
        var choose = shown.checked;
        onScreen().forEach(function (box) { box.checked = choose; });
        update();
    });
    // a box, the search, a state or tag pill or a host's collapse changes what is on screen; not
    // "Choose the VMs shown" itself: its input event comes before its change, which chooses the boxes
    function changed(event) {
        if (event.target !== shown) {
            setTimeout(update, 0);
        }
    }
    ["change", "input", "click"].forEach(function (type) { document.addEventListener(type, changed); });
    // and a filter that answers later (the address search) hides rows by itself
    var later = null;
    new MutationObserver(function () {
        clearTimeout(later);
        later = setTimeout(update, 50);
    }).observe(document.querySelector(".table-responsive") || document.body,
               {attributes: true, attributeFilter: ["hidden", "class"], subtree: true});
    // Enter in a text box would send the form with its first button, Start: in a snapshot's
    // name it takes the snapshots, in a tag (added or removed?) it sends nothing
    form.querySelectorAll("input[type='text']").forEach(function (box) {
        box.addEventListener("keydown", function (event) {
            if (event.key === "Enter" && !event.isComposing) {  // not an input method's choice
                event.preventDefault();
                if (box.name === "snapshot_name") {
                    form.querySelector("button[value='snapshot']").click();
                }
            }
        });
    });
    // their use in the same charts: nothing is changed, so nothing is reviewed
    document.getElementById("bulk-compare").onclick = event => {
        const query = new URLSearchParams(onScreen().filter(box => box.checked).map(box => ["vm", box.value]));
        location.assign(event.currentTarget.dataset.url + "?" + query);
    };
    // Shift-click selects a range in the current visible sort order.
    let anchor, approved;
    document.addEventListener("click", event => {
        if (!event.target.matches(selector)) return;
        const boxes = onScreen();
        const from = boxes.indexOf(anchor), to = boxes.indexOf(event.target);
        if (event.shiftKey && from >= 0 && to >= 0) {
            for (const box of boxes.slice(Math.min(from, to), Math.max(from, to) + 1)) {
                box.checked = event.target.checked;
            }
        }
        anchor = event.target;
    });
    // why the action is not for a VM in its state (libvirt's numbers)
    function reason(action, data) {
        const words = form.dataset, state = Number(data.powerState || NaN);
        if (action === "start") {
            if (state === 1 || state === 2) return words.running;
            if (state === 3 || state === 7) return words.suspended;
            if (state === 4) return words.stopping;
        } else if (action === "shutdown" || action === "force_off") {
            if (state === 5) return words.off;
            if (state === 4 && action === "shutdown") return words.stopping;
        }
        return words.unavailable;
    }
    function selection(button) {
        const action = button.value;
        const field = {snapshot: "snapshot_name", group_set: "vm_group", tag_add: "tag", tag_remove: "tag"}[action];
        const value = field ? form.elements[field].value.trim() : "";
        const included = [], skipped = [];
        for (const box of onScreen()) {
            if (!box.checked) continue;
            const data = box.dataset;
            const label = [data.vmName, data.vmHost].filter(Boolean).join(" · ");
            // these only change what the panel keeps of a VM
            const metadata = /^(tag|group|restart)_/.test(action);
            if (!metadata && (data.blocked || !data.actions.split(" ").includes(action))) {
                skipped.push({label, why: data.blocked || reason(action, data)});
            } else {
                included.push({box, label});
            }
        }
        const key = JSON.stringify([action, value, included.map(row => row.box.value), skipped]);
        return {included, skipped, value, key};
    }
    form.addEventListener("submit", event => {
        update();
        const button = event.submitter;
        if (!button || button.disabled || form.hidden) {
            event.preventDefault();
            return;
        }
        const {included, skipped, value, key} = selection(button);
        if (approved === key) {
            // Only submit the exact set shown in the review. Server checks still run per VM.
            const chosen = new Set(included.map(row => row.box));
            for (const box of onScreen()) box.checked = chosen.has(box);
            approved = null;
            return;
        }
        event.preventDefault();
        const review = document.createElement("div");
        review.className = "bulk-review";
        const groups = [[form.dataset.included, included.map(row => row.label)]];
        for (const why of new Set(skipped.map(row => row.why))) {
            groups.push([form.dataset.skipped + " · " + why, skipped.filter(row => row.why === why).map(row => row.label)]);
        }
        for (const [title, rows] of groups) {
            if (!rows.length) continue;
            const heading = document.createElement("h6");
            heading.textContent = title + " (" + rows.length + ")";
            const list = document.createElement("ul");
            for (const text of rows) {
                const item = document.createElement("li");
                item.textContent = text;
                list.append(item);
            }
            review.append(heading, list);
        }
        function send() {
            if (selection(button).key !== key) {
                update();
                if (!form.hidden) count.textContent = form.dataset.changed;
                return;
            }
            approved = key;
            try { form.requestSubmit(button); } finally { approved = null; }
        }
        const title = button.textContent.trim() + (value ? " · " + value : "");
        confirmAction(title, included.length ? button.dataset.question || form.dataset.review : form.dataset.nothing,
            button.value === "force_off", included.length ? send : null, button, review);
    });
    update();
})();

// whether VMs on screen are chosen, or a snapshot name or tag typed in the bar shown: the list's reload
// (poll.js pageInUse) waits meanwhile
function bulkPowerChosen() {
    return Array.prototype.some.call(document.querySelectorAll("input[name='vm'][form='bulk-power']:checked"),
        function (box) { return box.getClientRects().length > 0; })
        || Array.prototype.some.call(document.querySelectorAll("#bulk-power:not([hidden]) input[type='text']"),
            function (box) { return box.value.trim() !== ""; });
}
