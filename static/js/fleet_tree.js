(() => {
    const tree = document.querySelector('.fleet-tree');
    if (!tree) return;
    const prefix = 'fleet.' + tree.dataset.user + '.';
    function read(key) {
        try { return sessionStorage.getItem(prefix + key); } catch { return null; }
    }
    function save(key, value) {
        try { sessionStorage.setItem(prefix + key, value); } catch {}
    }
    const scroll = tree.querySelector('.fleet-scroll');
    const search = tree.querySelector('input');
    const nodes = [...tree.querySelectorAll('details')];
    for (const node of nodes) {
        const saved = read(node.dataset.key);
        if (node.querySelector('[aria-current]')) node.open = true;
        else if (saved !== null) node.open = saved === '1';
        node.addEventListener('toggle', () => {
            if (!search.value.trim()) save(node.dataset.key, node.open ? '1' : '0');
        });
    }
    scroll.scrollTop = Number(read('scroll'));
    const active = scroll.querySelector('[aria-current]');
    if (active) {
        const box = active.getBoundingClientRect(), panel = scroll.getBoundingClientRect();
        if (box.top < panel.top || box.bottom > panel.bottom) scroll.scrollTop += box.top - panel.top - 50;
    }
    scroll.addEventListener('scroll', () => save('scroll', scroll.scrollTop));
    search.oninput = () => {
        const text = search.value.trim().toLowerCase();
        for (const node of nodes) {
            if (!node.hasAttribute('data-open')) node.dataset.open = String(node.open);
            const match = node.firstElementChild.textContent.toLowerCase().includes(text);
            node.hidden = !node.textContent.toLowerCase().includes(text);
            if (text) node.open = !node.hidden;
            else {
                node.open = node.dataset.open === 'true';
                delete node.dataset.open;
            }
            for (const link of node.querySelectorAll(':scope > .tree-level > a')) {
                link.hidden = !match && !link.textContent.toLowerCase().includes(text);
            }
        }
    };
})();
