// A console button (data-url, data-window) opens the console in one window
// per VM: opening it again reloads that window.
document.addEventListener("click", function (event) {
    var button = event.target.closest("button[data-window]");
    if (button) window.open(button.dataset.url, button.dataset.window, "width=800,height=648,resizable=yes");
});

(() => {
    const open = document.getElementById("inline-open");
    if (!open) return;
    const container = document.getElementById("inline-console");
    const popup = document.getElementById("console_button");
    const close = document.getElementById("inline-close");
    function stop() {
        container.replaceChildren();
        open.hidden = false;
        close.hidden = true;
        open.setAttribute("aria-expanded", "false");
    }
    open.addEventListener("click", () => {
        const frame = document.createElement("iframe");
        frame.title = "VM console";
        frame.allowFullscreen = true;
        frame.src = popup.dataset.url + "?embedded=1";
        container.replaceChildren(frame);
        open.hidden = true;
        close.hidden = false;
        open.setAttribute("aria-expanded", "true");
        frame.focus();
    });
    function dismiss() {
        stop();
        open.focus();
    }
    close.addEventListener("click", dismiss);
    popup.addEventListener("click", stop);
    document.getElementById("access-tab").addEventListener("hidden.bs.tab", stop);
    window.addEventListener("message", event => {
        const frame = container.firstElementChild;
        if (frame && event.origin === location.origin && event.source === frame.contentWindow &&
            event.data === "molnheim:close-console") dismiss();
    });
})();
