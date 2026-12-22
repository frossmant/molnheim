// A console button (data-url, data-window) opens the console in one window
// per VM: opening it again reloads that window.
document.addEventListener("click", function (event) {
    var button = event.target.closest("button[data-window]");
    if (button) window.open(button.dataset.url, button.dataset.window, "width=800,height=648,resizable=yes");
});

(() => {
    const container = document.getElementById("inline-console");
    if (!container) return;
    const tab = document.getElementById("access-tab");
    const stop = () => container.replaceChildren();
    function start() {
        if (container.firstChild || !tab.classList.contains("active")) return;
        const frame = document.createElement("iframe");
        frame.title = "VM console";
        frame.allowFullscreen = true;
        frame.src = container.dataset.url + "?embedded=1";
        container.append(frame);
    }
    tab.addEventListener("shown.bs.tab", start);
    tab.addEventListener("hidden.bs.tab", stop);
    tab.addEventListener("click", () => requestAnimationFrame(start));
    document.getElementById("vm-screen")?.addEventListener("click", stop);
    window.addEventListener("message", event => {
        const frame = container.firstElementChild;
        if (!frame || event.origin !== location.origin || event.source !== frame.contentWindow) return;
        if (event.data === "molnheim:close-console") {
            stop();
            tab.focus();
        } else if (event.data?.type === "console-size") {
            const {width, height, bar} = event.data;
            frame.style.width = "min(100%, " + width + "px, " + (75 * width / height) + "vh)";
            frame.style.aspectRatio = width + " / " + height;
            frame.style.boxSizing = "content-box";
            frame.style.height = "auto";
            frame.style.marginInline = "auto";
            frame.style.height = (frame.clientWidth * height / width + bar) + "px";
        }
    });
    window.addEventListener("DOMContentLoaded", () => requestAnimationFrame(start));
})();
