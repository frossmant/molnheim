// The sticky navbar's height as --navbar-height on the page, for what sticks
// below it: themes give the navbar different heights, and a phone's menu opens it.
(function () {
    var navbar = document.querySelector(".navbar.sticky-top");
    if (!navbar) return;
    const layout = document.getElementById("nav-layout");
    const wide = window.matchMedia("(min-width: 1200px)");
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
        layout.hidden = !wide.matches;
        layout.setAttribute("aria-pressed", String(sidebar));
        document.body.classList.toggle("with-sidebar", wide.matches && sidebar);
        fit();
        measure();
    }
    if (layout) {
        layout.addEventListener("click", () => {
            sidebar = !sidebar;
            try { localStorage.setItem("molnheim.sidebar", sidebar ? "on" : "off"); } catch {}
            arrange();
        });
        wide.addEventListener("change", arrange);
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
