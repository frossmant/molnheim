// A row of tabs or sections that scrolls sideways on a phone (overflow-x-auto)
// keeps its current item in sight: centred in the row, the page stays put.
(function () {
    function centre(item) {
        var row = item.closest(".overflow-x-auto, .object-tabs, .health-parts > .nav-pills");
        if (!row) return;
        var box = row.getBoundingClientRect(), own = item.getBoundingClientRect();
        row.scrollLeft += own.left - box.left - (box.width - own.width) / 2;
    }
    // tabs that are out of sight at either end: molnheim.css draws an arrow there
    document.querySelectorAll(".object-tabs, .nav-tabs, .health-parts > .nav-pills").forEach(function (row) {
        function ends() {
            var after = row.scrollWidth - row.clientWidth - row.scrollLeft;
            row.classList.toggle("more-after", after > 8);
            row.classList.toggle("more-before", row.scrollLeft > 8 && row.scrollWidth - row.clientWidth > 8);
        }
        row.addEventListener("scroll", ends, {passive: true});
        new ResizeObserver(ends).observe(row);
    });
    document.addEventListener("shown.bs.tab", function (event) { centre(event.target); });
    document.querySelectorAll(".overflow-x-auto [aria-current], .object-tabs > [aria-current], .health-parts > .nav-pills > [aria-current], .object-tabs > .dropdown > .active").forEach(centre);
})();
