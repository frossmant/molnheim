// While a cluster's readiness is checked: how far it is, and the page with the answers once it ended.
(() => {
    const box = document.querySelector("[data-ready-running]"), bar = box.querySelector("[role=progressbar]");
    const address = new URL(location.href);
    address.searchParams.set("progress", "1");
    pollWhileVisible(1500, () => panelFetch(address).then(answer => answer.json()), told => {
        if (!told.running) { location.reload(); return; }
        bar.setAttribute("aria-valuenow", told.percent);
        bar.firstElementChild.style.width = told.percent + "%";
    }, 500);
})();
