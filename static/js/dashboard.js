(() => {
    const countsUrl = document.getElementById("instance-counts").dataset.url;
    const countsNotice = document.createElement('span');
    const refreshNotice = document.createElement('div');
    const filterNotice = document.createElement('div');
    function updateCounts() {
        const countsBox = document.getElementById('instance-counts');
        countsBox.after(countsNotice);
        return panelFetch(countsUrl, AbortSignal.timeout(15000)).then(response => response.json()).then(counts => {
            document.getElementById("instance-total").textContent = Object.values(counts).reduce((a, b) => a + b, 0);
            for (const cell of document.querySelectorAll("#instance-counts [data-count]")) {
                const key = cell.dataset.count;
                cell.textContent = counts[key];
                if (key === "paused" || key === "unknown") cell.parentElement.hidden = !counts[key];
            }
            panelFeedback.clear(countsNotice);
        }).catch(() => panelFeedback.failed(countsNotice, null, panelFeedback.stale));
    }
    updateCounts();
    // what the hosts are asked for comes after the page (instances.mine)
    for (const box of document.querySelectorAll("[data-load]")) {
        const notice = panelFeedback.notice(box);
        panelFeedback.loading(notice);
        const ask = () => panelFetch(box.dataset.load, AbortSignal.timeout(45000)).then(response => response.text());
        let shown = null;
        const show = html => {
            if (shown === html) return;
            shown = html;
            box.innerHTML = html;
        };
        ask().then(show).catch(() => panelFeedback.failed(notice));
        if (box.dataset.again) pollWhileVisible(1000 * box.dataset.again, ask, show);
    }
    const menu = document.getElementById("widget-menu");
    const id = menu.dataset.user;
    const get = key => { try { return localStorage.getItem(key); } catch { return null; } };
    // The sections, in the order the reader gave them: a list of the page's own, and one of the cards in .dash-panels
    const orderKey = "molnheim.widgets." + id;
    const nameOf = item => item.dataset.widget || "lists";
    const lists = [], choices = [], hideable = [];
    // at the page's end, the sections the reader hid: a click brings one back
    function drawHidden() {
        const line = document.getElementById("hidden-widgets");
        const away = hideable.filter(one => one.hidden());
        line.querySelectorAll("[data-show]").forEach(button => button.remove());
        for (const one of away) {
            const button = document.createElement("button");
            button.type = "button";
            button.className = "btn btn-sm btn-link";
            button.dataset.show = "";
            button.title = button.ariaLabel = line.dataset.show.replace("%(name)s", one.title);
            button.textContent = one.title;
            button.addEventListener("click", () => {
                one.input.click();
                document.querySelector("#hidden-widgets button")?.focus();
            });
            line.append(button);
        }
        line.hidden = !line.querySelector("button");
    }
    function saveOrder() {
        try { localStorage.setItem(orderKey, JSON.stringify(lists.map(list => [...list.box.children].map(row => row.dataset.name)))); } catch {}
    }
    function place(list) {
        const items = [...list.box.children].map(row => list.items.get(row.dataset.name));
        const mark = document.createComment("");
        list.items.values().next().value.parentElement.insertBefore(mark, list.first());
        mark.after(...items);
        mark.remove();
        [...list.box.children].forEach((row, i, rows) => {
            row.querySelector("[data-up]").disabled = i === 0;
            row.querySelector("[data-down]").disabled = i === rows.length - 1;
        });
    }
    function widgetList(items, saved) {
        const box = document.createElement("div");
        const list = {box, items: new Map(items.map(item => [nameOf(item), item]))};
        list.first = () => [...list.items.values()].reduce((a, b) => a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_PRECEDING ? b : a);
        list.original = [...list.items.keys()];
        lists.push(list);
        const known = (Array.isArray(saved) ? saved : []).filter(name => list.items.has(name));
        // one new since the order was kept comes after the one it follows on the page
        list.original.forEach((name, i) => { if (!known.includes(name)) known.splice(i ? known.indexOf(list.original[i - 1]) + 1 : 0, 0, name); });
        let dragged = null;
        for (const name of known) {
            const item = list.items.get(name);
            const row = document.createElement("div");
            row.dataset.name = name;
            row.draggable = true;
            const head = document.createElement("div");
            head.className = "widget-row d-flex align-items-center gap-1 text-nowrap py-1";
            const title = item.dataset.widgetGroup || item.querySelector("h2")?.textContent || name;
            const grip = document.createElement("i");
            grip.className = "bi bi-grip-vertical text-body-secondary";
            grip.title = menu.dataset.help;
            head.append(grip);
            const label = document.createElement("label");
            label.className = "flex-grow-1 me-3";
            if (item.dataset.widget) {
                const key = "molnheim.widget." + id + "." + name;
                const input = document.createElement("input");
                input.type = "checkbox";
                input.className = "form-check-input me-2";
                // one with nothing in it is shown only when chosen
                choices.push(() => {
                    input.checked = get(key) ? get(key) !== "off" : !item.hasAttribute("data-empty");
                    item.hidden = !input.checked;
                });
                input.addEventListener("change", () => {
                    item.hidden = !input.checked;
                    try { localStorage.setItem(key, input.checked ? "on" : "off"); } catch {}
                    drawHidden();
                });
                hideable.push({title: title.trim().replace(/\s+\d+$/, ""), input, hidden: () => get(key) === "off"});
                label.append(input);
            }
            label.append(title);
            head.append(label);
            for (const [way, icon] of [["up", "bi-chevron-up"], ["down", "bi-chevron-down"]]) {
                const button = document.createElement("button");
                button.type = "button";
                button.className = "btn btn-sm btn-link p-0";
                button.dataset[way] = "";
                const text = menu.dataset[way].replace("%(name)s", title.trim());
                button.title = text;
                button.setAttribute("aria-label", text);
                button.append(Object.assign(document.createElement("i"), {className: "bi " + icon}));
                button.addEventListener("click", () => {
                    if (way === "up") row.previousElementSibling?.before(row);
                    else row.nextElementSibling?.after(row);
                    place(list);
                    saveOrder();
                    (button.disabled ? row.querySelector("button:not(:disabled)") : button)?.focus();
                });
                head.append(button);
            }
            row.append(head);
            row.addEventListener("dragstart", event => {
                event.stopPropagation();
                dragged = row;
                event.dataTransfer.effectAllowed = "move";
                event.dataTransfer.setData("text/plain", name);
                row.classList.add("opacity-50");
            });
            row.addEventListener("dragover", event => {
                if (!dragged || dragged === row) return;  // one of another list is not for here
                event.preventDefault();
                const middle = row.getBoundingClientRect().top + row.offsetHeight / 2;
                if (event.clientY < middle) row.before(dragged); else row.after(dragged);
            });
            row.addEventListener("dragend", event => {
                event.stopPropagation();
                row.classList.remove("opacity-50");
                dragged = null;
                place(list);
                saveOrder();
            });
            box.append(row);
        }
        box.addEventListener("dragover", event => { if (dragged) event.preventDefault(); });
        box.addEventListener("drop", event => event.preventDefault());
        return list;
    }
    let savedOrder = [];
    try { savedOrder = JSON.parse(get(orderKey)) || []; } catch {}
    const cards = document.querySelector("[data-widget-group]");
    const outer = widgetList([...document.querySelectorAll("[data-widget], [data-widget-group]")].filter(item => !item.parentElement.closest("[data-widget-group]")), savedOrder[0]);
    if (cards) {  // the first level's alone
        const inner = widgetList([...cards.querySelectorAll("[data-widget]")], savedOrder[1]);
        inner.box.className = "ms-4";
        outer.box.querySelector('[data-name="lists"]').append(inner.box);
    }
    menu.append(outer.box);
    const again = document.createElement("button");
    again.type = "button";
    again.className = "btn btn-sm btn-link px-0";
    again.textContent = menu.dataset.reset;
    again.addEventListener("click", () => {
        for (const list of lists) {
            list.box.append(...list.original.map(name => [...list.box.children].find(row => row.dataset.name === name)));
            place(list);
        }
        try { localStorage.removeItem(orderKey); } catch {}
    });
    menu.append(again);
    lists.forEach(place);
    function favorites() {
        let count = 0;
        document.querySelectorAll("[data-star]").forEach(link => {
            link.hidden = get("molnheim.favorite." + id + "." + link.dataset.star) !== "1";
            if (!link.hidden) count++;
        });
        const none = document.getElementById("no-stars");
        if (none) none.hidden = count > 0;
        document.querySelector('[data-widget="Favorites"]')?.toggleAttribute("data-empty", !count);
        choices.forEach(draw => draw());
        drawHidden();
    }
    favorites();
    window.addEventListener("pageshow", favorites);
    window.addEventListener("storage", favorites);
    // Recent activity: the ten newest of all, or of one kind
    let activity = "";
    function drawActivity() {
        const box = document.querySelector('[data-widget="System events"]');
        if (!box) return;
        let shown = 0;
        for (const row of box.querySelectorAll("[data-kind]")) row.hidden = Boolean(activity) && row.dataset.kind !== activity || shown++ >= 10;
        box.querySelector("[data-none]").hidden = shown > 0;
        for (const button of box.querySelectorAll("[data-activity]")) {
            button.classList.toggle("active", button.dataset.activity === activity);
            button.setAttribute("aria-pressed", String(button.dataset.activity === activity));
        }
    }
    document.querySelector('[data-widget="System events"]')?.addEventListener("click", event => {
        const button = event.target.closest("[data-activity]");
        if (!button) return;
        activity = button.dataset.activity;
        drawActivity();
    });
    // Refresh cached data only. Preserve widget choices, open details and pending host selections.
    const panels = Array.from(document.querySelectorAll("[data-widget], #certificate-warnings"));
    const health = document.querySelector('[data-widget="Host health"]');
    let revision = 0;
    async function updateHealth() {
        const current = ++revision;
        const url = new URL(location.href);
        const form = document.getElementById('host-filters');
        const data = new FormData(form);
        url.searchParams.set('hours', data.get('hours'));
        url.searchParams.delete('host');
        for (const host of data.getAll('host')) url.searchParams.append('host', host);
        if (!data.has('host')) url.searchParams.set('host', 'none');
        url.searchParams.set('refresh', data.get('refresh') || '5');
        health.setAttribute('aria-busy', 'true');
        health.prepend(filterNotice);
        panelFeedback.loading(filterNotice);
        try {
            const response = await panelFetch(url.href, AbortSignal.timeout(30000));
            const next = new DOMParser().parseFromString(await response.text(), 'text/html');
            if (current !== revision) return;
            const updated = next.querySelector('[data-widget="Host health"]');
            if (!updated || next.getElementById('widget-menu')?.dataset.user !== id) throw Error();
            const active = document.activeElement;
            const focus = health.contains(active) && active.name ? [active.name, active.value] : null;
            history.replaceState(null, '', url);
            replacePanel(health, updated, false);
            if (focus) Array.from(document.getElementById('host-filters').elements)
                .find(el => el.name === focus[0] && el.value === focus[1])?.focus({preventScroll:true});
        } catch {
            if (current === revision) panelFeedback.failed(filterNotice, updateHealth, panelFeedback.stale);
        } finally {
            if (current === revision) health.removeAttribute('aria-busy');
        }
    }
    health?.addEventListener('change', event => {
        if (filterNotice.isConnected || event.target.name !== 'refresh' || health.hasAttribute('aria-busy')) return updateHealth();
        const url = new URL(location.href);
        url.searchParams.set('refresh', event.target.value);
        history.replaceState(null, '', url);
        revision++;
        for (const option of event.target.options) option.defaultSelected = option.selected;
        health.querySelector('.host-charts')?.setRefresh(Number(event.target.value) * 1000);
        for (const link of health.querySelectorAll('[data-all-hosts], .host-key a')) {
            const target = new URL(link.href);
            target.searchParams.set('refresh', event.target.value);
            link.href = target.href;
        }
    });
    health?.addEventListener('click', event => {
        const link = event.target.closest('[data-all-hosts], .host-key a');
        if (!link || event.ctrlKey || event.metaKey || event.shiftKey) return;
        event.preventDefault();
        const only = link.closest('.host-key')?.dataset.id;
        health.querySelectorAll('input[name=host]').forEach(box => box.checked = !only || box.value === only);
        updateHealth();
    });
    function replacePanel(panel, updated, preserve) {
        const open = new Set([...panel.querySelectorAll('details[open]')].map(d => d.querySelector('summary')?.textContent));
        updated.querySelectorAll('details').forEach(d => d.open = open.has(d.querySelector('summary')?.textContent));
        const old = panel.querySelector('.host-charts');
        const keep = preserve && old?.hasAttribute('data-live') && updated.querySelector('.host-charts[data-live]');
        if (keep) {
            // Temperature comes from worker samples. Replace only that chart on the dashboard timer.
            const sensor = old.querySelector('[data-metric="temperature"]');
            if (sensor) {
                Chart.getChart(sensor.querySelector('canvas'))?.destroy();
                sensor.remove();
            }
            const fresh = keep.querySelector('[data-metric="temperature"]');
            if (fresh) old.append(fresh);
            old.dataset.start = keep.dataset.start;
            keep.replaceWith(old);
        } else if (old) {
            old.stopPolling?.();
            old.querySelectorAll('canvas').forEach(c => Chart.getChart(c)?.destroy());
        }
        panel.querySelectorAll('[data-level-points]').forEach(c => Chart.getChart(c)?.destroy());
        panel.replaceChildren(...updated.childNodes);
        drawLevelCharts(panel);
        drawHeatmap();
        if (panel === health) drawHostCharts(Boolean(keep));
    }
    document.getElementById("fleet-summary").before(refreshNotice);
    pollWhileVisible(60000, () => {
        const version = revision;
        return panelFetch(location.href, AbortSignal.timeout(30000)).then(response => response.text())
            .then(html => ({html, version})).catch(() => ({html: '', version}));
    }, ({html, version}) => {
        const next = new DOMParser().parseFromString(html, "text/html");
        if (next.getElementById("widget-menu")?.dataset.user !== id) {
            panelFeedback.failed(refreshNotice, null, panelFeedback.stale);
            return;
        }
        panelFeedback.clear(refreshNotice);
        for (const panel of panels) {
            if (panel.contains(document.activeElement)) continue;
            if (Array.from(panel.querySelectorAll("select")).some(select =>
                Array.from(select.options).some(option => option.selected !== option.defaultSelected))) continue;
            if (panel.querySelector("input[name=host]:checked:not([checked]), input[name=host][checked]:not(:checked)")) continue;
            const updated = next.querySelector(panel.id ? "#" + panel.id : '[data-widget="' + panel.dataset.widget + '"]');
            if (!updated) continue;
            if (panel === health && (version !== revision || filterNotice.isConnected || panel.hasAttribute('aria-busy'))) continue;
            panel.toggleAttribute("data-empty", updated.hasAttribute("data-empty"));
            replacePanel(panel, updated, true);
        }
        drawActivity();
        favorites();
        updateCounts();
    });
})();
