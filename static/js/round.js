// The maintenance round's page while a host is in maintenance, its VMs move or the panel goes on by itself:
// read again every 15 seconds, unless the page is in use or not in view.
setInterval(async function () {
    const list = document.getElementById("round");
    if (document.hidden || list.contains(document.activeElement) || document.querySelector("dialog[open], .modal.show")) return;
    try {
        const response = await fetch(location.href);
        if (!response.ok || response.redirected) return;
        const page = new DOMParser().parseFromString(await response.text(), "text/html");
        const now = page.getElementById("round");
        if (now) list.replaceChildren(...now.children);
    } catch { /* the next round reads it */ }
}, 15000);
