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
    const menu = document.getElementById('tree-actions');
    for (const link of tree.querySelectorAll('.tree-link')) {
        const template = link.nextElementSibling;
        if (template?.tagName !== 'TEMPLATE') continue;
        if (link.dataset.uuid) {
            const row = document.createElement('div');
            row.className = 'tree-vm';
            link.before(row);
            row.append(link, template);
        }
        if (!menu.showPopover || !template.content.querySelector('a')) continue;
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'tree-more bi bi-three-dots';
        button.ariaLabel = tree.dataset.actions + ' · ' + link.querySelector('span').textContent;
        template.after(button);
        function open(x, y) {
            const heading = document.createElement('a');
            heading.className = 'fw-bold border-bottom';
            heading.href = link.href;
            heading.textContent = link.querySelector('span').textContent;
            menu.replaceChildren(heading, template.content.cloneNode(true));
            menu.showPopover();
            menu.style.left = Math.max(0, Math.min(x, innerWidth - menu.offsetWidth - 8)) + 'px';
            menu.style.top = Math.max(0, Math.min(y, innerHeight - menu.offsetHeight - 8)) + 'px';
            heading.focus({preventScroll:true});
        }
        button.onclick = event => {
            event.preventDefault();
            const rect = button.getBoundingClientRect();
            open(rect.left, rect.bottom);
        };
        link.oncontextmenu = event => {
            event.preventDefault();
            open(event.clientX, event.clientY);
        };
        link.onkeydown = event => {
            if (event.key === 'ContextMenu' || (event.shiftKey && event.key === 'F10')) {
                event.preventDefault();
                button.click();
            }
        };
    }
    menu.onclick = () => menu.hidePopover();
    menu.onkeydown = event => {
        if (!['ArrowDown', 'ArrowUp'].includes(event.key)) return;
        event.preventDefault();
        const links = [...menu.querySelectorAll('a')];
        links[(links.indexOf(document.activeElement) + (event.key === 'ArrowDown' ? 1 : -1) + links.length) % links.length].focus();
    };

    const states = {
        1: ['play-circle-fill text-success', tree.dataset.running],
        3: ['pause-circle-fill text-warning', tree.dataset.paused],
        5: ['stop-circle text-secondary', tree.dataset.stopped]
    };
    async function refresh() {
        try {
            if (document.hidden) return;
            const response = await fetch(tree.dataset.states);
            if (!response.ok || response.redirected) throw Error();
            const {computes} = await response.json();
            for (const link of tree.querySelectorAll('[data-host]')) {
                const host = computes[link.dataset.host];
                const icon = link.querySelector('i');
                if (!link.dataset.uuid) {
                    icon.className = 'bi bi-hdd-rack ' + (host?.ok ? 'text-success' : 'text-danger');
                    icon.title = host?.ok ? tree.dataset.online : tree.dataset.unknown;
                } else {
                    const state = host?.vms?.[link.dataset.uuid]?.[1];
                    const [glyph, label] = states[state] || ['display', tree.dataset.unknown];
                    icon.className = 'bi bi-' + glyph;
                    icon.title = label;
                }
                icon.setAttribute('role', 'img');
                icon.setAttribute('aria-label', icon.title);
            }
        } catch { /* Keep the last reading during a temporary outage. */ }
        finally { setTimeout(refresh, 30000); }
    }
    refresh();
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
            for (const link of node.querySelectorAll(':scope > .tree-level > .tree-vm')) {
                link.hidden = !match && !link.textContent.toLowerCase().includes(text);
            }
        }
    };
})();
