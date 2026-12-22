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
    const panel = tree.querySelector('#fleet-content');
    const toggle = tree.querySelector('button');
    function fold(hidden) {
        panel.hidden = hidden;
        tree.classList.toggle('folded', hidden);
        toggle.setAttribute('aria-expanded', String(!hidden));
        toggle.firstElementChild.className = hidden ? 'bi bi-chevron-down' : 'bi bi-chevron-up';
        if (hidden) tree.style.removeProperty('width');
    }
    fold(read('fold') === '1');
    toggle.onclick = () => {
        fold(!panel.hidden);
        save('fold', panel.hidden ? '1' : '0');
    };
    const search = tree.querySelector('input[type=search]');
    const nodes = [...tree.querySelectorAll('details[data-key]')];
    for (const node of nodes) {
        const saved = read(node.dataset.key);
        if (node.querySelector('[aria-current]')) node.open = true;
        else if (saved !== null) node.open = saved === '1';
        node.addEventListener('toggle', () => {
            if (!search.value.trim()) save(node.dataset.key, node.open ? '1' : '0');
        });
    }
    search.oninput = () => {
        const query = search.value.trim().toLowerCase();
        for (const node of nodes) {
            if (!node.hasAttribute('data-open')) node.dataset.open = String(node.open);
            node.hidden = !!query && !node.textContent.toLowerCase().includes(query);
            if (node.dataset.key.startsWith('host-')) {
                const match = node.firstElementChild.textContent.toLowerCase().includes(query);
                for (const link of node.querySelectorAll('.tree-level > a, [data-branches] a')) {
                    link.hidden = !match && !link.textContent.toLowerCase().includes(query);
                }
                for (const folder of node.querySelectorAll('details')) {
                    if (query && !match && folder.textContent.toLowerCase().includes(query)) folder.open = true;
                }
            }
            if (query) node.open = !node.hidden;
            else {
                node.open = node.dataset.open === 'true';
                delete node.dataset.open;
            }
        }
    };
    tree.addEventListener('toggle', async event => {
        const node = event.target;
        if (!node.open || !node.dataset.host || node.dataset.loaded) return;
        const output = node.querySelector('[data-resources]');
        node.dataset.loaded = '1';
        try {
            const response = await fetch(node.dataset.host);
            if (!response.ok || response.redirected) throw Error();
            const fragment = new DOMParser().parseFromString(await response.text(), 'text/html').querySelector('[data-branches]');
            if (!fragment) throw Error();
            output.replaceChildren(fragment);
            if (!fragment.querySelector('details')) delete node.dataset.loaded;
        } catch {
            delete node.dataset.loaded;
            output.textContent = '⚠';
        }
    }, true);
})();
