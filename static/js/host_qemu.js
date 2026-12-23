// The Host Resources tab (host_resources.html): the hosts' QEMU versions, read from the hosts after the page loads.
(async () => {
    const box = document.getElementById('host-qemu');
    try {
        const response = await fetch(box.dataset.url);
        if (!response.ok || response.redirected) throw Error();
        const table = new DOMParser().parseFromString(await response.text(), 'text/html').querySelector('.table-responsive');
        if (!table) throw Error();
        box.replaceChildren(table);
    } catch {
        box.firstElementChild.textContent = box.dataset.failed;
    }
})();
