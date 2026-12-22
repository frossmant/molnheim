(() => {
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
        try {
            const response = await panelFetch(url.href);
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
            if (current === revision) location.assign(url.href);
        } finally {
            if (current === revision) health.removeAttribute('aria-busy');
        }
    }
    health?.addEventListener('change', updateHealth);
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
        if (keep) keep.replaceWith(old);
        else if (old) {
            old.stopPolling?.();
            old.querySelectorAll('canvas').forEach(c => Chart.getChart(c)?.destroy());
        }
        panel.replaceChildren(...updated.childNodes);
        if (!keep && panel === health) drawHostCharts();
    }
    pollWhileVisible(60000, () => {
        const version = revision;
        return panelFetch(location.href).then(response => response.text()).then(html => ({html, version}));
    }, ({html, version}) => {
        const next = new DOMParser().parseFromString(html, "text/html");
        if (next.getElementById("widget-menu")?.dataset.user !== id) return;
        for (const panel of panels) {
            if (panel.contains(document.activeElement)) continue;
            if (Array.from(panel.querySelectorAll("select")).some(select =>
                Array.from(select.options).some(option => option.selected !== option.defaultSelected))) continue;
            if (panel.querySelector("input[name=host]:checked:not([checked]), input[name=host][checked]:not(:checked)")) continue;
            const updated = next.querySelector(panel.id ? "#" + panel.id : '[data-widget="' + panel.dataset.widget + '"]');
            if (!updated) continue;
            if (panel === health && (version !== revision || panel.hasAttribute('aria-busy'))) continue;
            replacePanel(panel, updated, true);
        }
        favorites();
    });
})();
