// A console button (data-url, data-window) opens the console in one window
// per VM: opening it again reloads that window.
document.addEventListener("click", function (event) {
    const trigger = event.target.closest("button[data-window], a[data-window]");
    if (!trigger) return;
    event.preventDefault();
    window.open(trigger.dataset.url || trigger.href, trigger.dataset.window, "width=800,height=648,resizable=yes");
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
            tab.focus({preventScroll: true});
        } else if (event.data?.type === "console-size") {
            const {width, height, bar} = event.data;
            if (![width, height, bar].every(Number.isFinite) || width <= 0 || height <= 0 || bar < 0) return;
            // Keep the toolbar full width. noVNC centers the scaled guest inside the available height.
            frame.style.height = (Math.min(frame.clientWidth * height / width, innerHeight * 0.75) + bar) + "px";
        }
    });
    window.addEventListener("DOMContentLoaded", () => requestAnimationFrame(start));
})();
