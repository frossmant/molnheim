(() => {
    const dialog = document.getElementById('command-palette');
    const trigger = document.getElementById('command-open');
    const input = dialog.querySelector('input');
    const list = dialog.querySelector('[role=listbox]');
    const status = dialog.querySelector('[role=status]');
    if (/Mac|iPhone|iPad/.test(navigator.platform)) trigger.querySelector('kbd').textContent = '⌘ K';
    let index, items, timer, generation = 0, pending, failure;

    // What can be done with a VM: "restart web-03", or a VM's name alone, which lists it all.
    const templates = document.getElementById('command-verbs');
    const verbs = [...templates.content.querySelectorAll('[data-verb]')].map(link => ({
        label: link.textContent.trim(), icon: link.querySelector('i').className, href: link.getAttribute('href'), ...link.dataset,
        words: (link.dataset.words + ' ' + link.textContent).toLowerCase().trim().split(/\s+/)
    }));
    let guests = [], states = {};
    const here = () => document.querySelector('#vm-summary') && location.pathname;
    function applies(verb, vm) {
        const state = states[vm.host + ':' + vm.uuid];
        return vm.may.includes(verb.needs) && (!verb.state || state === undefined || verb.state.split(' ').includes(String(state)));
    }
    function run(verb, vm) {
        const href = verb.href.replace('/0/', '/' + (verb.verb === 'console' ? vm.host : vm.pk) + '/').replace(/0{8}-[0-]+/, vm.uuid);
        if (verb.verb === 'console') return window.open(href, 'console-' + vm.uuid, 'width=800,height=648,resizable=yes');
        if (verb.post === undefined) {
            if (new URL(href, location.href).href === location.href) return location.reload();
            return location.assign(href);
        }
        const send = () => {
            const form = document.createElement('form');
            form.method = 'post';
            form.action = href;
            const key = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('');
            const token = document.querySelector('#navbar input[name=csrfmiddlewaretoken]').value;
            for (const [name, value] of [['csrfmiddlewaretoken', token], ['submission_key', key]]) {
                form.append(Object.assign(document.createElement('input'), {type: 'hidden', name, value}));
            }
            document.body.append(form);
            form.submit();
        };
        if (verb.asks === undefined) return send();
        confirmAction(verb.label + ' · ' + vm.name, templates.dataset.question.replace('%(name)s', vm.name), false, send, null);
    }
    function actions(words) {
        if (!words[0]) return [];
        const found = [];
        const hits = verb => words.filter(word => word.length > 1 && verb.words.some(known => known.startsWith(word)));
        for (const verb of verbs) {
            const said = hits(verb);
            const names = words.filter(word => !said.includes(word));
            if (!said.length) continue;
            // the more of the words are the verb's, the earlier it is; without a VM's name, the VM of this page
            for (const vm of guests) {
                if (!(names.length ? names.every(word => vm.search.includes(word)) : vm.href === here()) || !applies(verb, vm)) continue;
                found.push({verb, vm, rank: said.length * 10 + (names.includes(vm.name.toLowerCase()) ? 5 : 0)});
            }
        }
        if (!found.length) {  // a name that is one VM's: all it can do
            const named = guests.filter(vm => words.every(word => vm.name.toLowerCase().includes(word)));
            const vm = named.length === 1 ? named[0] : named.find(vm => vm.name.toLowerCase() === words.join(' '));
            if (vm) for (const verb of verbs) if (applies(verb, vm)) found.push({verb, vm, rank: 0});
        }
        found.sort((a, b) => b.rank - a.rank);
        return found.slice(0, 20).map(({verb, vm, rank}) => ({
            label: verb.label + ' · ' + vm.name, icon: verb.icon, href: '#', act: () => run(verb, vm), after: !rank
        }));
    }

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
        const doing = actions(words);
        const shown = items.filter(item => item.search && words.every(word => item.search.includes(word)));
        // told to do something, that is first; a VM's name alone finds the VM first
        for (const item of [...matches, ...doing.filter(item => !item.after), ...shown, ...doing.filter(item => item.after)]) {
            const row = document.createElement('a');
            row.href = item.href;
            if (item.act) row.onclick = event => {
                event.preventDefault();
                dialog.close();
                item.act();
            };
            else if (item.tab) row.onclick = event => {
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
                act: 'adminPanel' in link.dataset || 'ownPanel' in link.dataset ? () => link.click() : undefined,  // beside the page, as from the menu
                search: (label + ' ' + (link.dataset.keywords || '')).toLowerCase()});
            if (link.dataset.vm) guests.push({...link.dataset, pk: link.dataset.vm, href: link.getAttribute('href'),
                may: link.dataset.may.split(' '), search: items.at(-1).search});
        }
    }

    trigger.onclick = async () => {
        if (dialog.open) return input.focus();
        const token = ++generation;
        items = [];
        guests = [];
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
        // which of them run: what does not apply now is left out once that is known
        fetch(templates.dataset.states).then(response => response.json()).then(data => {
            states = {};
            for (const [host, answer] of Object.entries(data.computes)) {
                for (const [uuid, vm] of Object.entries(answer.vms || {})) states[host + ':' + uuid] = vm[1];
            }
            if (token === generation && !pending) render();
        }).catch(() => {});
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
