(() => {
    const dialog = document.getElementById('command-palette');
    const trigger = document.getElementById('command-open');
    const input = dialog.querySelector('input');
    const list = dialog.querySelector('[role=listbox]');
    const status = dialog.querySelector('[role=status]');
    if (/Mac|iPhone|iPad/.test(navigator.platform)) trigger.querySelector('kbd').textContent = '⌘ K';
    let index, items, timer, generation = 0, pending, failure;

    function select(i) {
        if (!list.children.length) return;
        list.children[index]?.setAttribute('aria-selected', 'false');
        index = (i + list.children.length) % list.children.length;
        const row = list.children[index];
        row.setAttribute('aria-selected', 'true');
        input.setAttribute('aria-activedescendant', row.id);
        row.scrollIntoView({block: 'nearest'});
    }

    function render(matches = []) {
        const words = input.value.toLowerCase().trim().split(/\s+/);
        list.replaceChildren();
        input.removeAttribute('aria-activedescendant');
        for (const item of [...matches, ...items]) {
            if (item.search && !words.every(word => item.search.includes(word))) continue;
            const row = document.createElement('a');
            row.href = item.href;
            if (item.tab) row.onclick = event => {
                event.preventDefault();
                dialog.close();
                item.tab.click();
                item.tab.focus({preventScroll:true});
            };
            row.id = 'command-' + list.children.length;
            row.tabIndex = -1;
            row.setAttribute('role', 'option');
            row.textContent = item.label;
            const icon = document.createElement('i');
            icon.className = item.icon;
            row.prepend(icon);
            list.append(row);
            if (list.children.length >= 50) break;
        }
        select(0);
        status.textContent = failure ? '⚠' : pending ? '…' : list.children.length ? '↑ ↓   ↵   Esc  ·  ' + status.dataset.address : status.dataset.empty;
    }

    function search() {
        clearTimeout(timer);
        render();
        const q = input.value.trim();
        const token = generation;
        if (!/^[\da-f:.]+$/i.test(q) || !/[.:]/.test(q)) return;
        timer = setTimeout(async () => {
            try {
                const response = await fetch(dialog.dataset.address + '?q=' + encodeURIComponent(q));
                if (!response.ok) return;
                const data = await response.json();
                if (token === generation && input.value.trim() === q) {
                    render(data.matches.filter(m => m.url).map(m => ({
                        href: m.url, label: [m.vm, m.address, m.mac].filter(Boolean).join(' · '), icon: 'bi bi-ethernet'
                    })));
                }
            } catch { /* Local results remain available. */ }
        }, 300);
    }

    function collect(links) {
        for (const link of links) {
            if (/logout/.test(link.href) || link.getAttribute('href').startsWith('#')) continue;
            const label = link.title || link.textContent.trim().replace(/\s+/g, ' ');
            items.push({label, href: link.href, icon: link.querySelector('i')?.className || 'bi bi-arrow-up-right',
                search: (label + ' ' + (link.dataset.keywords || '')).toLowerCase()});
        }
    }

    trigger.onclick = async () => {
        if (dialog.open) return input.focus();
        const token = ++generation;
        items = [];
        pending = true;
        failure = false;
        input.value = '';
        dialog.showModal();
        for (const tab of document.querySelectorAll('#navbtn button[role=tab]:not(:disabled)')) {
            const label = tab.textContent.trim() + ' · ' + document.getElementById('vm-name').textContent.trim();
            items.push({tab, label, href: tab.dataset.bsTarget, icon: tab.querySelector('i')?.className || 'bi bi-display',
                search: label.toLowerCase()});
        }
        collect(document.querySelectorAll('#navbar a.nav-link[href], #navbar a.dropdown-item[href]'));
        render();
        try {
            const response = await fetch(document.getElementById('work-dock').dataset.inventory + '?palette=1');
            const root = new DOMParser().parseFromString(await response.text(), 'text/html').querySelector('[data-commands]');
            if (token !== generation) return;
            if (!response.ok || root?.dataset.commands !== document.getElementById('notifications').dataset.user) throw Error();
            collect(root.querySelectorAll('a[href]'));
        } catch { if (token === generation) failure = true; }
        if (token === generation) {
            pending = false;
            search();
        }
    };
    dialog.querySelector('button').onclick = () => dialog.close();
    dialog.onclose = () => { generation++; clearTimeout(timer); };
    input.oninput = search;
    input.onkeydown = e => {
        if (e.isComposing) return;
        if (e.key === 'Enter') list.children[index]?.click();
        else if (['ArrowDown', 'ArrowUp'].includes(e.key)) {
            e.preventDefault();
            select(index + (e.key === 'ArrowDown' ? 1 : -1));
        }
    };
    document.addEventListener('keydown', e => {
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k' && !document.querySelector('.modal.show, dialog[open]')) {
            e.preventDefault();
            trigger.click();
        }
    });
})();
