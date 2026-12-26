// The Protection page of a cluster: what can be done with the VMs that are ticked, each at the side of the page.
(() => {
    const bar = document.getElementById('cover-bar'), all = document.getElementById('cover-all');
    if (!bar) return;
    const boxes = [...document.querySelectorAll('[data-cover-vm]')], told = bar.querySelector('[data-count]');
    function draw() {
        const chosen = boxes.filter(box => box.checked), query = new URLSearchParams(chosen.map(box => ['vm', box.value]));
        bar.hidden = !chosen.length;
        told.textContent = told.dataset.text.replace('%(count)s', chosen.length);
        for (const link of bar.querySelectorAll('[data-href]')) link.href = link.dataset.href + '?' + query;
        all.checked = chosen.length === boxes.length;
        all.indeterminate = chosen.length > 0 && !all.checked;
    }
    all.addEventListener('change', () => {
        for (const box of boxes) box.checked = all.checked;
        draw();
    });
    for (const box of boxes) box.addEventListener('change', draw);
    draw();  // a browser may keep the ticks when it goes back
})();
