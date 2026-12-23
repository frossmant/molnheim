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
    const menu = document.getElementById("widget-menu");
    const id = menu.dataset.user;
    const get = key => { try { return localStorage.getItem(key); } catch { return null; } };
    document.querySelectorAll("[data-widget]").forEach(panel => {
        const key = "molnheim.widget." + id + "." + panel.dataset.widget;
        const label = document.createElement("label");
        label.className = "d-block text-nowrap py-1";
        const input = document.createElement("input");
        input.type = "checkbox";
        input.className = "form-check-input me-2";
        input.checked = get(key) !== "off";
        panel.hidden = !input.checked;
        input.addEventListener("change", () => {
            panel.hidden = !input.checked;
            try { localStorage.setItem(key, input.checked ? "on" : "off"); } catch {}
        });
        label.append(input, panel.querySelector("h2")?.textContent || panel.dataset.widget);
        menu.append(label);
    });
    function favorites() {
        let count = 0;
        document.querySelectorAll("[data-star]").forEach(link => {
            link.hidden = get("molnheim.favorite." + id + "." + link.dataset.star) !== "1";
            if (!link.hidden) count++;
        });
        document.getElementById("no-stars").hidden = count > 0;
    }
    favorites();
    window.addEventListener("pageshow", favorites);
    window.addEventListener("storage", favorites);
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
        panel.replaceChildren(...updated.childNodes);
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
            replacePanel(panel, updated, true);
        }
        favorites();
        updateCounts();
    });
})();
