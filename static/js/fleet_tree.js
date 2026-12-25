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
            if (!node.hasAttribute('data-open')) save(node.dataset.key, node.open ? '1' : '0');
        });
    }
    // branches with neither a host nor a VM: hidden, but for the one open, until the reader shows them
    const empties = tree.querySelector('#inventory-empty');
    const bare = nodes.filter(node => !node.querySelector('[data-host], [aria-current]') && !node.parentElement.closest('details:has([data-host])'));
    function hideEmpty(hidden) {
        tree.classList.toggle('hide-empty', hidden);
        empties.setAttribute('aria-pressed', String(hidden));
        empties.title = hidden ? empties.dataset.show : empties.dataset.hide;
        empties.setAttribute('aria-label', empties.title);
        empties.firstElementChild.className = hidden ? 'bi bi-eye-slash' : 'bi bi-eye';
    }
    for (const node of bare) node.classList.add('tree-empty');
    empties.hidden = !bare.length;
    let hideNow = true;
    try { hideNow = localStorage.getItem(prefix + 'empties') !== '0'; } catch {}
    hideEmpty(hideNow);
    empties.onclick = () => {
        hideEmpty(!tree.classList.contains('hide-empty'));
        try { localStorage.setItem(prefix + 'empties', tree.classList.contains('hide-empty') ? '1' : '0'); } catch {}
    };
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
            if (!form.dataset.plan) {
                const {memory, quiesce} = form.elements;
                if (memory && quiesce) memory.onchange = () => { quiesce.disabled = memory.checked; };
                return;
            }
            const host = form.elements.compute_id;
            const storage = form.querySelector('[data-storage]');
            const live = form.elements.live_migrate;
            function transfer() {
                const peer = host.selectedOptions[0]?.hasAttribute('data-peer');
                if (live) live.disabled = !peer;
                const runningLive = peer && live?.checked;
                if (form.elements.autoconverge) {
                    form.elements.autoconverge.disabled = !runningLive;
                    form.elements.compress.disabled = !runningLive;
                    form.querySelector('[data-live]').hidden = !runningLive;
                    form.querySelector('[data-pause]').hidden = !host.value || runningLive;
                }
            }
            if (live) live.onchange = transfer;
            transfer();
            let revision = 0;
            host.onchange = async () => {
                const current = ++revision;
                submit.disabled = true;
                storage.replaceChildren();
                transfer();
                if (!host.value) return;
                storage.textContent = quick.dataset.checking;
                try {
                    const url = new URL(form.dataset.plan, location.href);
                    url.searchParams.set('compute_id', host.value);
                    const plan = await (await panelFetch(url, AbortSignal.timeout(60000))).text();
                    if (current !== revision || !form.isConnected) return;
                    storage.innerHTML = plan;
                    for (const field of storage.querySelectorAll('[id], label[for]')) {
                        if (field.id) field.id = 'quick-' + field.id;
                        if (field.htmlFor) field.htmlFor = 'quick-' + field.htmlFor;
                    }
                    submit.disabled = !!storage.querySelector('[data-refused]') || !storage.querySelector('[data-migration-check]');
                } catch {
                    if (current === revision) panelFeedback.failed(panelFeedback.notice(storage), host.onchange, quick.dataset.error);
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
    const tools = tree.querySelector('.tree-tools');
    const filter = tools.querySelector('select');
    const guests = [...scroll.querySelectorAll('a[data-uuid]')];
    const recent = new Set((read('recent') || '').split(',').filter(Boolean));
    const selected = guests.find(link => link.hasAttribute('aria-current'));
    if (selected) {
        recent.delete(selected.dataset.uuid);
        recent.add(selected.dataset.uuid);
        if (recent.size > 10) recent.delete(recent.values().next().value);
        save('recent', [...recent].join(','));
    }

    function filterTree(refreshOnly = false) {
        const text = search.value.trim().toLowerCase();
        const mode = filter.value;
        const filtering = Boolean(text || mode);
        for (const link of guests) {
            const vm = link.dataset;
            const matches = !mode || mode === vm.state || (mode === 'warning' && vm.alert) ||
                (mode === 'busy' && vm.activity) || (mode === 'pin' && vm.pinned === '1') ||
                (mode === 'recent' && recent.has(vm.uuid));
            const name = [link.querySelector('span').textContent, vm.group, vm.hostName].join(' ').toLowerCase();
            link.parentElement.hidden = !matches || !name.includes(text);
        }
        let count = 0;
        for (let i = nodes.length - 1; i >= 0; --i) {
            const node = nodes[i];
            if (!filtering) {
                node.hidden = false;
                if (node.hasAttribute('data-open')) {
                    node.open = node.dataset.open === 'true';
                    delete node.dataset.open;
                }
                continue;
            }
            const self = !mode && node.firstElementChild.textContent.toLowerCase().includes(text) &&
                !(tree.classList.contains('hide-empty') && node.classList.contains('tree-empty'));
            const visible = self || node.querySelector(':scope > .tree-level > :is(details,.tree-vm):not([hidden])');
            if (!node.hasAttribute('data-open')) node.dataset.open = String(node.open);
            if (refreshOnly !== true || node.hidden) node.open = !!visible;
            node.hidden = !visible;
            if (visible) count++;
        }
        tree.querySelector('#tree-no-match').hidden = !filtering || count > 0;
    }
    empties.addEventListener('click', () => filterTree());
    search.oninput = filterTree;
    filter.onchange = filterTree;
    for (const button of tools.querySelectorAll('button')) {
        button.onclick = () => {
            const expand = button.hasAttribute('data-expand-all');
            for (const node of nodes) if (!node.hidden) node.open = expand;
        };
    }

    const favoriteKey = link => 'molnheim.favorite.' + tree.dataset.user + '.' + link.dataset.uuid;
    function paintPin(link, pinned) {
        const pin = link.parentElement.querySelector('button');
        link.dataset.pinned = pinned ? '1' : '0';
        pin.setAttribute('aria-pressed', String(pinned));
        pin.title = (pinned ? tools.dataset.unpin : tools.dataset.pin) + ' · ' + link.querySelector('span').textContent;
        pin.setAttribute('aria-label', pin.title);
        pin.className = 'tree-pin bi ' + (pinned ? 'bi-star-fill text-warning' : 'bi-star');
    }
    function syncPins() {
        for (const link of guests) {
            let pinned = false;
            try { pinned = localStorage.getItem(favoriteKey(link)) === '1'; } catch {}
            paintPin(link, pinned);
        }
        if (filter.value === 'pin') filterTree();
    }
    for (const link of guests) {
        const pin = document.createElement('button');
        pin.type = 'button';
        link.parentElement.append(pin);
        pin.onclick = () => {
            const pinned = link.dataset.pinned !== '1';
            const star = [...document.querySelectorAll('tr [data-favorite]')].find(el => el.dataset.favorite === link.dataset.uuid);
            if (star && star.getAttribute('aria-pressed') !== String(pinned)) star.click();
            try {
                if (pinned) localStorage.setItem(favoriteKey(link), '1');
                else localStorage.removeItem(favoriteKey(link));
            } catch {}
            paintPin(link, pinned);
            if (filter.value === 'pin') filterTree();
        };
    }
    syncPins();
    window.addEventListener('storage', syncPins);
    document.addEventListener('click', event => {
        if (event.target.closest('tr [data-favorite]')) queueMicrotask(syncPins);
    });

    const grip = tree.querySelector('.tree-resizer');
    function resize(value) {
        const width = Math.min(520, Math.max(240, Math.round(value)));
        tree.closest('.fleet-layout').style.setProperty('--tree-width', width + 'px');
        grip.setAttribute('aria-valuenow', width);
        try { localStorage.setItem(prefix + 'width', width); } catch {}
    }
    try { resize(Number(localStorage.getItem(prefix + 'width')) || 272); } catch {}
    grip.onpointerdown = event => {
        if (event.button !== 0) return;
        grip.setPointerCapture(event.pointerId);
    };
    grip.onpointermove = event => {
        if (grip.hasPointerCapture(event.pointerId)) resize(event.clientX - tree.getBoundingClientRect().left);
    };
    grip.ondblclick = () => resize(272);
    grip.onkeydown = event => {
        const step = {ArrowLeft: -16, ArrowRight: 16}[event.key];
        if (step) {
            event.preventDefault();
            resize(tree.offsetWidth + step);
        }
    };
    tree.addEventListener('keydown', event => {
        if (event.altKey || event.ctrlKey || event.metaKey) return;
        const link = event.target.closest('a.tree-link') || event.target.closest('summary')?.querySelector('a');
        if (event.key === 'Escape' && (search.value || filter.value)) {
            search.value = filter.value = '';
            search.focus();
            filterTree();
            return;
        }
        if (!link && event.target !== search) return;
        if (!['ArrowDown','ArrowUp','ArrowLeft','ArrowRight','Home','End'].includes(event.key)) return;
        if (!link && event.key !== 'ArrowDown') return;
        const links = [...scroll.querySelectorAll('a.tree-link')].filter(el => el.getClientRects().length);
        const index = links.indexOf(link);
        const branch = link?.closest('summary')?.parentElement;
        event.preventDefault();
        if (event.key === 'ArrowLeft') {
            if (branch?.open) branch.open = false;
            else (branch || link).parentElement.closest('details')?.querySelector('summary a')?.focus();
        } else if (event.key === 'ArrowRight') {
            if (branch && !branch.open) branch.open = true;
            else if (links[index + 1] && branch?.contains(links[index + 1])) links[index + 1].focus();
        } else {
            const next = {Home: 0, End: links.length - 1, ArrowDown: index + 1, ArrowUp: index - 1};
            links[next[event.key]]?.focus();
        }
    });

    function badge(icon, label) {
        icon.hidden = !label;
        icon.title = label;
        icon.setAttribute('role', 'img');
        icon.setAttribute('aria-label', label);
    }
    function paint(link, state, warning, drift, activity) {
        const [glyph, label] = states[state] || ['display', tree.dataset.unknown];
        const icon = link.querySelector('i');
        icon.className = 'bi bi-' + glyph;
        badge(icon, label);
        const vm = link.dataset;
        vm.state = state ?? '';
        const agent = vm.state === '1' && vm.agent && tree.dataset[vm.agent];
        vm.alert = [warning, drift && tree.dataset.differs, agent].filter(Boolean).join(' · ');
        badge(link.querySelector('[data-alert]'), vm.alert);
        const labelNow = activity?.label || '';
        if (link === menuSource && labelNow !== vm.activity) menu.hidePopover();
        vm.activity = labelNow;
        const task = link.querySelector('[data-task]');
        if (activity?.icon) task.className = 'bi bi-' + activity.icon + ' text-info';
        badge(task, labelNow);
        link.querySelector('[data-percent]').textContent = Number.isFinite(activity?.percent) ? activity.percent + '%' : '';
    }
    for (const link of guests) {
        const vm = link.dataset;
        paint(link, vm.state, vm.warning, vm.differs && ['1','3'].includes(vm.state), {label: vm.activity,
            percent: parseInt(link.querySelector('[data-percent]').textContent, 10)});
    }
    document.addEventListener('vm:progress', ({detail: {uuid, percent}}) => {
        for (const link of guests) {
            if (uuid && link.dataset.uuid === uuid && link.dataset.activity) link.querySelector('[data-percent]').textContent = Number.isFinite(percent) ? percent + '%' : '';
        }
    });
    // Delay guest-agent work until the pointer or keyboard focus settles.
    const preview = tree.querySelector('.tree-preview');
    const addressCache = new WeakMap();
    let previewTimer, previewLink, pending;
    function dismissPreview() {
        clearTimeout(previewTimer);
        pending?.abort();
        previewLink = null;
        if (preview.matches(':popover-open')) preview.hidePopover();
    }
    function renderPreview(link) {
        const vm = link.dataset;
        const [cores, memory] = link.sizes || [];
        const size = [cores && cores + ' vCPU', memory && Math.round(memory / 1024) + ' MiB ' + preview.dataset.memory];
        const address = vm.state === '1' && !vm.activity && addressCache.get(link)?.value;
        const lines = [link.querySelector('span').textContent, vm.hostName, size.filter(Boolean).join(' · '),
            address && preview.dataset.address + ' · ' + address, vm.activity, vm.alert];
        preview.textContent = lines.filter(Boolean).join('\n');
        if (!preview.matches(':popover-open')) preview.showPopover();
        const rect = link.getBoundingClientRect();
        preview.style.left = Math.max(4, Math.min(rect.right + 12, innerWidth - preview.offsetWidth - 8)) + 'px';
        preview.style.top = Math.max(4, Math.min(rect.top, innerHeight - preview.offsetHeight - 8)) + 'px';
    }
    function schedulePreview(link) {
        dismissPreview();
        previewLink = link;
        previewTimer = setTimeout(async () => {
            if (dragged || !link.getClientRects().length || menu.matches(':popover-open')) return;
            renderPreview(link);
            if (link.dataset.activity || link.dataset.state !== '1' || addressCache.get(link)?.until > Date.now()) return;
            pending = new AbortController();
            const controller = pending;
            const timeout = setTimeout(() => controller.abort(), 5000);
            try {
                const response = await fetch(link.dataset.addressUrl, {signal: controller.signal});
                if (!response.ok || response.redirected) return;
                const addresses = Object.values(await response.json());
                const value = addresses.flatMap(nic => nic.ipv4 || []).join(', ') ||
                    addresses.flatMap(nic => nic.ipv6 || []).join(', ');
                addressCache.set(link, {value, until: Date.now() + 60000});
                if (previewLink === link && !controller.signal.aborted) renderPreview(link);
            } catch { /* The host and resource summary remains useful without an address. */ }
            finally { clearTimeout(timeout); }
        }, 550);
    }
    if (preview.showPopover) {
        for (const link of guests) {
            link.addEventListener('pointerenter', event => {
                if (event.pointerType === 'mouse') schedulePreview(link);
            });
            link.addEventListener('focus', () => { if (link.matches(':focus-visible')) schedulePreview(link); });
            for (const event of ['pointerleave', 'blur']) {
                link.addEventListener(event, () => { if (previewLink === link) dismissPreview(); });
            }
        }
        for (const event of ['pointerdown', 'contextmenu', 'dragstart', 'keydown']) {
            tree.addEventListener(event, dismissPreview, true);
        }
        scroll.addEventListener('scroll', dismissPreview);
        window.addEventListener('resize', dismissPreview);
    }

    const warningBox = document.createElement('div');
    tools.after(warningBox);
    async function refresh() {
        try {
            if (document.hidden) return;
            const response = await panelFetch(tree.dataset.states, AbortSignal.timeout(15000));
            if (!response.ok || response.redirected) throw Error();
            const {computes, warnings = {}, agents = {}, activities = {}, differs = []} = await response.json();
            for (const link of tree.querySelectorAll('[data-host]')) {
                const host = computes[link.dataset.host];
                const icon = link.querySelector('i');
                if (!link.dataset.uuid) {
                    icon.className = 'bi bi-hdd-rack ' + (host?.ok ? 'text-success' : host?.off ? 'text-body-secondary' : host?.slow ? 'text-warning' : 'text-danger');
                    badge(icon, host?.ok ? tree.dataset.online : host?.off ? host.off : host?.slow ? tree.dataset.slow : tree.dataset.unknown);
                    continue;
                }
                const state = host?.vms?.[link.dataset.uuid]?.[1];
                const key = link.dataset.host + ':' + link.dataset.uuid;
                link.dataset.agent = agents[key] || '';
                const warning = warnings[key];
                const drift = [1, 3].includes(state) && differs.includes(key);
                link.sizes = host?.sizes?.[link.dataset.uuid];
                paint(link, state, warning, drift, activities[link.dataset.uuid]);
                if (previewLink === link && preview.matches(':popover-open')) renderPreview(link);
            }
            if (filter.value) filterTree(true);
            panelFeedback.clear(warningBox);
        } catch {
            if (!warningBox.hasChildNodes()) panelFeedback.failed(warningBox, null, tree.dataset.stale);
        }
        finally { if (!window.sessionEnded) setTimeout(refresh, 30000); }
    }
    refresh();
})();
