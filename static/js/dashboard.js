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
    pollWhileVisible(60000, () => panelFetch(location.href).then(response => response.text()), html => {
        const next = new DOMParser().parseFromString(html, "text/html");
        if (next.getElementById("widget-menu")?.dataset.user !== id) return;
        for (const panel of panels) {
            if (panel.contains(document.activeElement)) continue;
            if (Array.from(panel.querySelectorAll("select")).some(select =>
                Array.from(select.options).some(option => option.selected !== option.defaultSelected))) continue;
            if (panel.querySelector("input[name=host]:checked:not([checked]), input[name=host][checked]:not(:checked)")) continue;
            const updated = next.querySelector(panel.id ? "#" + panel.id : '[data-widget="' + panel.dataset.widget + '"]');
            if (!updated) continue;
            const details = panel.querySelectorAll("details");
            updated.querySelectorAll("details").forEach((detail, i) => {
                if (details[i]?.open) detail.open = true;
            });
            const old = panel.querySelector(".host-charts");
            if (old?.hasAttribute("data-live")) updated.querySelector(".host-charts")?.replaceWith(old);
            else old?.querySelectorAll("canvas").forEach(c => Chart.getChart(c)?.destroy());
            panel.replaceChildren(...updated.childNodes);
            if (old && !old.hasAttribute("data-live")) drawHostCharts();
        }
        favorites();
    });
})();
