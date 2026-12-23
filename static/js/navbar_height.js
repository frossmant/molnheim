// The sticky navbar's height as --navbar-height on the page, for what sticks
// below it: themes give the navbar different heights, and a phone's menu opens it.
(function () {
    var navbar = document.querySelector(".navbar.sticky-top");
    if (!navbar) return;
    const layout = document.getElementById("nav-layout");
    const wide = window.matchMedia("(min-width: 1200px)");
    const icons = document.getElementById("nav-icons");
    let compact = false;
    try { compact = localStorage.getItem("molnheim.icons") === "on"; } catch {}
    for (const link of navbar.querySelectorAll(".nav-link, .dropdown-item")) {
        const label = link.title || link.textContent.trim();
        link.title = label;
        if (!link.hasAttribute("aria-label") && !link.querySelector(".badge")) link.setAttribute("aria-label", label);
    }
    // The inventory is a part of the menu where that is a column: the sidebar, and a phone's menu. Beside an
    // icons-only sidebar, or under a top menu, it keeps a column of its own.
    const slot = document.getElementById("nav-tree");
    const tree = slot && document.querySelector(".fleet-tree");
    const place = tree && document.createComment("inventory");
    tree?.before(place);
    const narrow = window.matchMedia("(max-width: 991px)");
    function plant() {
        if (!tree) return;
        const within = narrow.matches || (document.body.classList.contains("with-sidebar") && !document.body.classList.contains("icons-only"));
        if (within !== slot.contains(tree)) within ? slot.append(tree) : place.after(tree);
        slot.hidden = !within;
        document.body.classList.toggle("tree-in-nav", within);
    }
    try {  // the width the reader gave the column, on the pages without the tree too
        const width = Number(localStorage.getItem("fleet." + document.getElementById("notifications")?.dataset.user + ".width"));
        if (width) document.documentElement.style.setProperty("--tree-width", Math.min(520, Math.max(240, width)) + "px");
    } catch {}
    let sidebar = true;
    try { sidebar = localStorage.getItem("molnheim.sidebar") !== "off"; } catch {}
    function fit() {
        navbar.classList.remove("nav-compact", "nav-tight");
        if (!wide.matches || document.body.classList.contains("with-sidebar")) return;
        const links = [...navbar.querySelectorAll("#navbar .nav-link")];
        const wrapped = () => links.some(link => Math.abs(link.getBoundingClientRect().top -
            links[0].getBoundingClientRect().top) > 4);
        if (wrapped()) navbar.classList.add("nav-compact");
        if (wrapped()) navbar.classList.add("nav-tight");
    }
    function arrange() {
        icons.hidden = !wide.matches || !sidebar;
        document.body.classList.toggle("icons-only", !icons.hidden && compact);
        icons.setAttribute("aria-pressed", String(compact));
        icons.firstElementChild.className = compact ? "bi bi-chevron-bar-right" : "bi bi-chevron-bar-left";
        layout.hidden = !wide.matches;
        layout.setAttribute("aria-pressed", String(sidebar));
        document.body.classList.toggle("with-sidebar", wide.matches && sidebar);
        plant();
        fit();
        measure();
    }
    if (layout && icons) {
        icons.onclick = () => {
            compact = !compact;
            try { localStorage.setItem("molnheim.icons", compact ? "on" : "off"); } catch {}
            arrange();
        };
        layout.addEventListener("click", () => {
            sidebar = !sidebar;
            try { localStorage.setItem("molnheim.sidebar", sidebar ? "on" : "off"); } catch {}
            arrange();
        });
        wide.addEventListener("change", arrange);
        narrow.addEventListener("change", arrange);
        document.addEventListener("nav-counts", fit);
        window.addEventListener("resize", fit);
        document.fonts?.ready.then(fit);
        document.getElementById("molnheim_css")?.addEventListener("load", fit);
        arrange();
    }
    function measure() {
        document.documentElement.style.setProperty("--navbar-height", (document.body.classList.contains("with-sidebar") ? 0 : navbar.offsetHeight) + "px");
    }
    measure();
    if (window.ResizeObserver) new ResizeObserver(measure).observe(navbar);
})();
