/* The files of a backup: a host takes some seconds to open each folder, so the page says that it is at it. */
(function () {
    const note = document.getElementById("folder-opening");
    function show() { note.hidden = false; note.scrollIntoView({block: "nearest"}); }
    document.addEventListener("click", event => {
        const link = event.target.closest('a[href^="?"]');
        if (link && !event.defaultPrevented && !event.ctrlKey && !event.metaKey && !event.shiftKey) show();
    });
    document.querySelector("form[data-slow]")?.addEventListener("submit", show);
    window.addEventListener("pageshow", () => { note.hidden = true; });  // back from the next folder
})();
