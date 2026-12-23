(() => {
    document.addEventListener('click', async event => {
        const link = event.target.closest('a[data-cluster-dialog]');
        if (!link || event.ctrlKey || event.metaKey || event.shiftKey || !window.HTMLDialogElement) return;
        event.preventDefault();
        try {
            const response = await fetch(link.href);
            const page = new DOMParser().parseFromString(await response.text(), 'text/html');
            const form = page.querySelector('#cluster-editor');
            if (!form) return location.assign(link.href);
            const editor = document.createElement('dialog');
            editor.className = 'bg-body text-body rounded border p-0';
            editor.style.width = 'min(52rem, 95vw)';
            editor.setAttribute('aria-label', link.textContent.trim());
            form.querySelector('[data-dismiss-editor]').onclick = e => {
                e.preventDefault();
                editor.close();
            };
            editor.append(form);
            editor.onclose = () => editor.remove();
            document.body.append(editor);
            editor.showModal();
        } catch {
            location.assign(link.href);
        }
    }, true);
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
    const toggle = tree.querySelector('#inventory-toggle');
    function setCollapsed(collapsed) {
        tree.closest('.fleet-layout').classList.toggle('inventory-collapsed', collapsed);
        toggle.setAttribute('aria-expanded', String(!collapsed));
        toggle.title = collapsed ? toggle.dataset.expand : toggle.dataset.collapse;
        toggle.setAttribute('aria-label', toggle.title);
        toggle.firstElementChild.className = collapsed ? 'bi bi-chevron-bar-right' : 'bi bi-chevron-bar-left';
        search.hidden = scroll.hidden = collapsed;
        tree.classList.toggle('closed', collapsed);
    }
    // on a phone it is above the page, not beside it: closed until it is opened
    setCollapsed(read('collapsed') === null ? matchMedia('(max-width: 991px)').matches : read('collapsed') === '1');
    toggle.onclick = () => {
        setCollapsed(!scroll.hidden);
        save('collapsed', scroll.hidden ? '1' : '0');
        if (!scroll.hidden) scroll.scrollTop = Number(read('scroll'));
    };
    const nodes = [...tree.querySelectorAll('details')];
    for (const node of nodes) {
        const saved = read(node.dataset.key);
        if (node.querySelector('[aria-current]')) node.open = true;
        else if (saved !== null) node.open = saved === '1';
        node.addEventListener('toggle', () => {
            if (!search.value.trim()) save(node.dataset.key, node.open ? '1' : '0');
        });
    }
    // branches with neither a host nor a VM, hidden while the reader wants it so
    const empties = tree.querySelector('#inventory-empty');
    const bare = nodes.filter(node => !node.querySelector('[data-host]') && !node.parentElement.closest('details:has([data-host])'));
    function hideEmpty(hidden) {
        tree.classList.toggle('hide-empty', hidden);
        empties.setAttribute('aria-pressed', String(hidden));
        empties.title = hidden ? empties.dataset.show : empties.dataset.hide;
        empties.setAttribute('aria-label', empties.title);
        empties.firstElementChild.className = hidden ? 'bi bi-eye-slash' : 'bi bi-eye';
        try { localStorage.setItem(prefix + 'empty', hidden ? '1' : '0'); } catch {}
    }
    for (const node of bare) node.classList.add('tree-empty');
    empties.hidden = !bare.length;
    let hideNow = false;
    try { hideNow = localStorage.getItem(prefix + 'empty') === '1'; } catch {}
    hideEmpty(hideNow);
    empties.onclick = () => hideEmpty(!tree.classList.contains('hide-empty'));
    scroll.scrollTop = Number(read('scroll'));
    const active = scroll.querySelector('[aria-current]');
    if (active) {
        const box = active.getBoundingClientRect(), panel = scroll.getBoundingClientRect();
        if (box.top < panel.top || box.bottom > panel.bottom) scroll.scrollTop += box.top - panel.top - 50;
    }
    scroll.addEventListener('scroll', () => { if (!scroll.hidden) save('scroll', scroll.scrollTop); });
    const move = document.getElementById('inventory-move');
    let dragged, highlighted;
    function highlight(target) {
        highlighted?.classList.remove('tree-drop');
        highlighted = target;
        highlighted?.classList.add('tree-drop');
    }
    tree.addEventListener('dragstart', event => {
        dragged = event.target.closest('[data-move]');
        if (dragged?.dataset.activity) {
            dragged = null;
            event.preventDefault();
            return;
        }
        if (!dragged?.dataset.cluster) return;
        event.dataTransfer.clearData();
        event.dataTransfer.setData('text/plain', dragged.querySelector('span').textContent);
        event.dataTransfer.effectAllowed = 'move';
    });
    function destination(event) {
        const target = event.target.closest('[data-drop-cluster]');
        if (!target || !dragged?.dataset.cluster || target.dataset.dropCluster !== dragged.dataset.cluster) return null;
        const source = dragged.dataset.group;
        const parent = target.dataset.group;
        if (parent === source) return null;
        if (dragged.hasAttribute('data-folder')) {
            if (parent.startsWith(source + ' / ')) return null;
            const leaf = source.split(' / ').pop();
            const next = parent ? parent + ' / ' + leaf : leaf;
            if (next === source) return null;
        }
        return target;
    }
    tree.addEventListener('dragover', event => {
        if (!dragged) return;
        event.preventDefault();
        const target = destination(event);
        event.dataTransfer.dropEffect = target ? 'move' : 'none';
        if (target !== highlighted) highlight(target);
    });
    tree.addEventListener('dragleave', event => {
        if (!tree.contains(event.relatedTarget)) highlight(null);
    });
    tree.addEventListener('dragend', () => {
        dragged = null;
        highlight(null);
    });
    tree.addEventListener('drop', event => {
        if (!dragged) return;
        event.preventDefault();
        const target = destination(event);
        highlight(null);
        if (!target) return;
        moveItem(dragged, target);
    });
    function moveItem(item, target) {
        move.action = item.dataset.move;
        move.elements.cluster_id.value = item.dataset.cluster;
        move.elements.previous_group.value = item.dataset.group;
        move.elements.vm_group.value = target.dataset.group;
        for (let node = target.closest('details'); node; node = node.parentElement.closest('details')) {
            save(node.dataset.key, '1');
        }
        move.requestSubmit();
    }
    const picker = document.getElementById('move-group');
    const select = picker.querySelector('select');
    const submit = picker.querySelector('[type=submit]');
    picker.querySelector('[type=button]').onclick = () => picker.close();
    function pickGroup(vm) {
        const targets = [...tree.querySelectorAll('summary[data-drop-cluster]')]
            .filter(target => target.dataset.dropCluster === vm.dataset.cluster);
        picker.querySelector('p').textContent = vm.querySelector('span').textContent;
        select.replaceChildren(...targets.map(target => new Option(target.dataset.group || select.dataset.root, target.dataset.group)));
        select.value = vm.dataset.group;
        select.onchange = () => { submit.disabled = select.selectedIndex < 0 || select.value === vm.dataset.group; };
        select.onchange();
        picker.querySelector('form').onsubmit = event => {
            event.preventDefault();
            if (submit.disabled) return;
            picker.close();
            moveItem(vm, targets[select.selectedIndex]);
        };
        picker.showModal();
    }
    let menuSource;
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
        link.setAttribute('aria-haspopup', 'true');
        link.setAttribute('aria-keyshortcuts', 'Shift+F10');
        function open(x, y) {
            menuSource = link;
            const heading = document.createElement(link.closest('summary[data-group]:not([data-group=""])') ? 'div' : 'a');
            heading.className = 'fw-bold border-bottom px-3 py-2';
            heading.href = link.href;
            heading.textContent = link.querySelector('span').textContent;
            menu.replaceChildren(heading);
            if (link.dataset.activity) {
                const status = document.createElement('span');
                status.className = 'px-3 py-2 text-info';
                status.textContent = link.dataset.activity;
                menu.append(status);
            } else {
                menu.append(template.content.cloneNode(true));
            }
            for (const action of menu.querySelectorAll('[data-power]')) {
                if (action.dataset.power !== link.dataset.state) action.remove();
            }
            menu.showPopover();
            menu.style.left = Math.max(0, Math.min(x, innerWidth - menu.offsetWidth - 8)) + 'px';
            menu.style.top = Math.max(0, Math.min(y, innerHeight - menu.offsetHeight - 8)) + 'px';
            (heading.tagName === 'DIV' ? menu.querySelector('a') : heading).focus({preventScroll:true});
        }
        link.oncontextmenu = event => {
            event.preventDefault();
            open(event.clientX, event.clientY);
        };
        link.onkeydown = event => {
            if (event.key === 'ContextMenu' || (event.shiftKey && event.key === 'F10')) {
                event.preventDefault();
                const rect = link.getBoundingClientRect();
                open(rect.left, rect.bottom);
            }
        };
    }
    const quick = document.getElementById('quick-vm');
    const content = quick.querySelector('[data-content]');
    quick.querySelector('[data-cancel]').onclick = () => quick.close();
    quick.onclose = () => content.replaceChildren();

    async function quickAction(link, source) {
        quick.querySelector('h2').textContent = link.textContent.trim();
        quick.querySelector('[data-vm]').textContent = source.querySelector('span').textContent;
        quick.querySelector('[data-full]').href = link.href;
        const loading = document.createElement('span');
        loading.textContent = quick.dataset.loading;
        content.replaceChildren(loading);
        quick.showModal();
        try {
            const response = await panelFetch(link.dataset.quick);
            const html = await response.text();
            if (!loading.isConnected || !quick.open) return;
            content.innerHTML = html;
            const form = content.querySelector('form');
            if (!form) return;
            form.querySelector('input:not([type=hidden]), select').focus();
            const submit = form.querySelector('[type=submit]');
            form.onsubmit = event => {
                if (submit.disabled) event.preventDefault();
                submit.disabled = true;
            };
            if (!form.dataset.plan) return;
            const host = form.elements.compute_id;
            const storage = form.querySelector('[data-storage]');
            let revision = 0;
            host.onchange = async () => {
                const current = ++revision;
                submit.disabled = true;
                storage.replaceChildren();
                if (form.elements.live_migrate) {
                    const live = host.selectedOptions[0].hasAttribute('data-peer');
                    form.elements.live_migrate.disabled = !live;
                    form.querySelector('[data-live]').hidden = !live;
                    form.querySelector('[data-pause]').hidden = !host.value || live;
                }
                if (!host.value) return;
                storage.textContent = quick.dataset.checking;
                try {
                    const url = new URL(form.dataset.plan, location.href);
                    url.searchParams.set('compute_id', host.value);
                    const plan = await (await panelFetch(url)).text();
                    if (current !== revision || !form.isConnected) return;
                    storage.innerHTML = plan;
                    for (const field of storage.querySelectorAll('[id], label[for]')) {
                        if (field.id) field.id = 'quick-' + field.id;
                        if (field.htmlFor) field.htmlFor = 'quick-' + field.htmlFor;
                    }
                    submit.disabled = !!storage.querySelector('[data-refused]') || !plan.trim();
                } catch {
                    if (current === revision) storage.textContent = quick.dataset.error;
                }
            };
        } catch {
            if (loading.isConnected) loading.textContent = quick.dataset.error;
        }
    }

    const dialog = document.getElementById('new-folder');
    dialog.querySelector('button').onclick = () => dialog.close();
    menu.onclick = event => {
        const link = event.target.closest('a');
        menu.hidePopover();
        if (!link?.hasAttribute('href') || !dialog.showModal) return;
        if (link.dataset.quick) {
            event.preventDefault();
            quickAction(link, menuSource);
            return;
        }
        if (link.hasAttribute('data-pick-group') && menuSource.dataset.cluster) {
            event.preventDefault();
            pickGroup(menuSource);
            return;
        }
        const params = new URL(link.href).searchParams;
        const change = params.get('change');
        const create = params.get('create');
        const power = link.dataset.power;
        if (!create && !power && !change && !(params.has('manage') && params.get('group') === '1')) return;
        event.preventDefault();
        const remove = ['remove', 'delete_organization', 'delete_cluster'].includes(change);
        const move = change === 'move_cluster';
        const noName = remove || move || change === 'default' || !!power;
        const select = dialog.querySelector('select');
        select.replaceChildren();
        select.hidden = select.disabled = !(move || (create === 'cluster' && !params.has('site')));
        if (!select.disabled) {
            const current = new URL(menuSource.href).searchParams;
            for (const site of tree.querySelectorAll('details[data-key^="site:"]')) {
                const value = site.dataset.key.slice(5);
                const dest = new URLSearchParams(value);
                const sameOrg = dest.get('customer') === current.get('customer');
                if (move ? sameOrg && dest.get('site') === current.get('site') : !sameOrg) continue;
                select.add(new Option((dest.get('customer') || 'Default') + ' / ' + dest.get('site'), value));
            }
        }
        dialog.querySelector('form').onsubmit = event => {
            if (create === 'cluster' && !select.disabled) {
                const url = new URL(link.href);
                url.searchParams.set('site', new URLSearchParams(select.value).get('site'));
                event.target.action = url.href;
            }
        };
        const parent = params.get('parent') || '';
        dialog.querySelector('form').action = link.href;
        dialog.querySelector('h2').textContent = link.textContent;
        dialog.querySelector('p').textContent = change === 'remove'
            ? params.get('old') + ' · ' + dialog.dataset.removeQuestion
            : [menuSource.querySelector('span').textContent, link.dataset.question || parent].filter(Boolean).join(' · ');
        const input = dialog.querySelector('#folder-name');
        input.disabled = input.hidden = dialog.querySelector('label').hidden = noName;
        input.value = link.dataset.edit || '';
        input.maxLength = Math.max(0, 80 - (parent ? parent.length + 3 : 0));
        const button = dialog.querySelector('button:last-child');
        button.textContent = noName && change !== "remove" ? link.textContent : remove ? dialog.dataset.remove : change ? dialog.dataset.save : dialog.dataset.create;
        button.disabled = !select.disabled && !select.options.length;
        button.className = remove || power === '1' ? 'btn btn-danger' : 'btn btn-primary';
        dialog.showModal();
    };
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
            const {computes, warnings = {}, activities = {}, differs = []} = await response.json();
            for (const link of tree.querySelectorAll('[data-host]')) {
                const host = computes[link.dataset.host];
                const icon = link.querySelector('i');
                if (!link.dataset.uuid) {
                    icon.className = 'bi bi-hdd-rack ' + (host?.ok ? 'text-success' : 'text-danger');
                    icon.title = host?.ok ? tree.dataset.online : tree.dataset.unknown;
                } else {
                    const state = host?.vms?.[link.dataset.uuid]?.[1];
                    link.dataset.state = state ?? '';
                    const [glyph, label] = states[state] || ['display', tree.dataset.unknown];
                    // the open VM's page has just read it; the others are as the worker last did
                    const page = link.getAttribute('aria-current') === 'page'
                        ? document.getElementById('vm-summary')?.dataset : undefined;
                    const current = page?.snapshotWarning;
                    const warning = state && (current ?? warnings[link.dataset.host + ':' + link.dataset.uuid]);
                    icon.className = 'bi bi-' + (warning ? 'exclamation-triangle-fill text-warning' : glyph);
                    icon.title = warning ? label + ' · ' + warning : label;
                    // only a VM that runs or is paused can differ from its saved settings
                    if ([1, 3].includes(state) && (page?.differs ?? differs.includes(link.dataset.host + ':' + link.dataset.uuid))) {
                        icon.classList.remove('text-success');
                        icon.classList.add('text-warning');
                        icon.title += ' · ' + tree.dataset.differs;
                    }
                    const activity = activities[link.dataset.uuid];
                    const labelNow = activity?.label || '';
                    if (link === menuSource && labelNow !== link.dataset.activity) menu.hidePopover();
                    link.dataset.activity = labelNow;
                    if (activity) {
                        icon.className = 'bi bi-' + activity.icon + ' text-info';
                        icon.title = labelNow + ' · ' + icon.title;
                    }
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
