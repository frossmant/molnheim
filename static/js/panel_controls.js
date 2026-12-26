// This page is the panel of another one (vm_panel.js): Escape closes that, but for a dialog on top of the section.
if (document.body.hasAttribute("data-panel")) document.addEventListener("keydown", event => {
    if (event.key === "Escape" && document.querySelectorAll(".modal.show, dialog[open]").length < 2) {
        window.frameElement?.dispatchEvent(new CustomEvent("panel-close"));
    }
});

// a page of a panel (vm_panel.js) without its frame, such as in a tab of its own: with the menus
if (window.top === window && document.querySelector("body[data-panel] > .panel-pages")) {
    const address = new URL(location.href);
    address.searchParams.delete("panel");
    // without the address it comes from: a browser that does not tell how a page is shown (over plain http) would be led back here, again and again
    const quiet = document.createElement("meta");
    quiet.name = "referrer";
    quiet.content = "no-referrer";
    document.head.append(quiet);
    location.replace(address.href);
}

// Draw the page in a bundled theme, without saving it. What else tells dark from light changes once its
// stylesheet has come, so that the two are never mixed.
function applyTheme(name, dark) {
    if (!/^[a-z0-9_-]+$/i.test(name)) return;
    const link = document.getElementById("molnheim_css"), root = document.documentElement;
    const other = document.getElementById("molnheim_css_dark");  // a theme that follows the computer has two
    const href = new URL(name + ".min.css", link.href).href;
    const settle = () => {
        if (link.href !== href) return;  // another was chosen meanwhile
        root.dataset.panelTheme = name;
        if (dark) root.dataset.bsTheme = "dark"; else delete root.dataset.bsTheme;
        if (other) other.disabled = true;
    };
    if (link.href === href && !link.media) return settle();
    link.addEventListener("load", settle, {once: true});
    link.media = "";
    link.href = href;
}

// The panel's default theme (Settings) is shown as it is chosen, and saved by its button.
document.querySelectorAll("[data-preview-theme]").forEach(select => {
    const root = document.documentElement;
    const before = [root.dataset.panelTheme, root.dataset.bsTheme === "dark"];
    const reset = document.createElement("button");
    reset.type = "button";
    reset.className = "btn btn-sm btn-link";
    reset.textContent = select.dataset.previewTheme;
    reset.hidden = true;
    select.after(reset);
    select.addEventListener("change", () => {
        applyTheme(select.value, select.selectedOptions[0].hasAttribute("data-dark"));
        reset.hidden = false;
    });
    reset.onclick = () => {
        applyTheme(...before);
        select.selectedIndex = Math.max(0, Array.from(select.options).findIndex(option => option.defaultSelected));
        reset.hidden = true;
    };
});

document.querySelectorAll("table[data-grid]").forEach(table => {
    const tools = table.dataset.tools ? document.getElementById(table.dataset.tools) : table.closest(".table-responsive").previousElementSibling;
    if (!tools?.matches("[data-grid-tools]")) return;
    tools.hidden = false;
    const [prev, next] = tools.querySelectorAll("button");
    const limit = tools.querySelector("select");
    const columns = tools.querySelector("details");
    const headings = [...table.tHead.rows[0].cells];
    headings.forEach((heading, i) => {
        if (i === 0 || i === headings.length - 1 || (i === 1 && table.querySelector("[data-search]"))) return;
        const label = document.createElement("label");
        label.className = "d-block small mt-1";
        const box = document.createElement("input");
        box.type = "checkbox";
        box.checked = true;
        label.append(box, " " + heading.textContent.trim());
        columns.querySelector(".grid-menu").append(label);
        const key = "molnheim.column." + location.pathname + "." + heading.textContent.trim();
        box.checked = !heading.hasAttribute("data-off");  // one shown only when asked for
        try { box.checked = (localStorage.getItem(key) || (box.checked ? "show" : "hide")) !== "hide"; } catch {}
        function apply() {
            for (const row of table.rows) {
                if (!row.hasAttribute("data-group-header")) row.cells[i]?.classList.toggle("grid-hidden", !box.checked);
                else {
                    const span = headings.length - row.cells.length + 1;
                    if (i > span) row.cells[i - span + 1]?.classList.toggle("grid-hidden", !box.checked);
                    else row.cells[1].colSpan = headings.slice(1, span + 1).filter(cell => !cell.classList.contains("grid-hidden")).length;
                }
            }
        }
        apply();
        box.onchange = () => {
            apply();
            try { localStorage.setItem(key, box.checked ? "show" : "hide"); } catch {}
        };
    });
    document.addEventListener("click", event => { if (!columns.contains(event.target)) columns.open = false; });
    columns.addEventListener("keydown", event => { if (event.key === "Escape") { columns.open = false; columns.firstElementChild.focus(); } });
    let page = 0;
    function draw() {
        const rows = [...table.querySelectorAll("tbody tr:not([data-group-header])")].filter(row => !row.hidden);
        const size = Number(limit.value) || rows.length || 1;
        const pages = Math.max(1, Math.ceil(rows.length / size));
        page = Math.min(page, pages - 1);
        rows.forEach((row, i) => {
            const offPage = Math.floor(i / size) !== page;
            row.classList.toggle("grid-hidden", offPage);
            if (offPage) row.querySelectorAll('input[name="vm"]:checked').forEach(box => { box.checked = false; });
        });
        for (const group of table.tBodies) {
            group.querySelector("[data-group-header]")?.classList.toggle("grid-hidden",
                !group.querySelector("tr:not([data-group-header]):not([hidden]):not(.grid-hidden)"));
        }
        for (const part of [prev, next, tools.querySelector("[role=status]")]) part.hidden = pages === 1;
        prev.disabled = page === 0;
        next.disabled = page + 1 >= pages;
        tools.querySelector("[role=status]").textContent = (page + 1) + " / " + pages;
    }
    function first() { page = 0; draw(); }
    prev.onclick = () => { page--; draw(); };
    next.onclick = () => { page++; draw(); };
    limit.onchange = first;
    table.addEventListener("afterSort", first);
    document.addEventListener("panel-filter", first);
    draw();
});

// Cancel of a form in steps: beside a list (vm_panel.js) it closes the panel, on a page of its own it is a link.
if (document.body.hasAttribute("data-panel")) document.addEventListener("click", event => {
    if (!event.target.closest("[data-panel-cancel]")) return;
    event.preventDefault();
    window.frameElement?.dispatchEvent(new CustomEvent("panel-close", {detail: {discard: true}}));
});

// the page's tab in sight where the tabs are scrolled (a phone)
for (const tab of document.querySelectorAll("#main .nav-tabs .nav-link.active")) {
    const row = tab.closest(".nav-tabs");
    row.scrollLeft = tab.offsetLeft - row.offsetLeft - (row.clientWidth - tab.offsetWidth) / 2;
}
