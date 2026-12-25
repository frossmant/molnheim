// A cluster's redundancy groups (computes/redundancy.html): hosts are dragged between the sides, or moved by the list on each. What
// happens if a side is lost is worked out again at once; the server checks it, VM by VM, when the groups are saved.
(() => {
    const form = document.getElementById('redundancy-form');
    if (!form) return;
    const groups = form.querySelector('[data-groups]'), OWN = 1048576;  // KiB of memory left to a host
    const sides = () => [...form.querySelectorAll('[data-at]')].filter(side => side.dataset.name !== 'C' || 'third' in side.closest('[data-group]').dataset);
    const fill = (text, values) => text.replace(/%\((\w+)\)s/g, (all, name) => values[name] ?? all);
    const size = kib => new Intl.NumberFormat(document.documentElement.lang, {maximumFractionDigits: 0}).format(Math.max(0, kib) / OWN) + ' GiB';

    // lost: the sides whose VMs start on the others; told in the last of them, or in C when A and B are lost
    function verdict(lost, others_, into = lost[0]) {
        const inside = parts => parts.flatMap(side => [...side.querySelectorAll('[data-host]')]), called = parts => parts.map(side => side.dataset.name).join(' + ');
        const room = parts => inside(parts).reduce((sum, host) => sum + Math.max(0, Number(host.dataset.size || 0) - Number(host.dataset.used || 0) - OWN), 0);
        const hosts = inside(lost), need = hosts.reduce((sum, host) => sum + Number(host.dataset.need || 0), 0);
        if (others_.length > 1 && need <= room(others_.slice(0, 1))) others_ = others_.slice(0, 1);  // the DR site only where the other side is too small
        const others = inside(others_), free = room(others_), box = into.querySelector('[data-verdict]'), both = lost.length > 1;
        box.className = 'small mb-0 mt-2 text-body-secondary';
        box.textContent = '';
        if (!hosts.length || !others.length) return;
        const known = [...hosts, ...others].every(host => host.dataset.size);
        const values = {side: called(lost), other: called(others_), need: size(need), free: size(free)};
        const text = !known ? 'unknown' : !need ? 'none' : need <= free ? 'fits' : 'short';
        if (both && !['fits', 'short'].includes(text)) return;
        box.textContent = fill(form.dataset[both ? {fits: 'bothFits', short: 'bothShort'}[text] : text], values);
        if (text === 'short') box.className = 'small mb-0 mt-2 ' + (both ? 'text-warning-emphasis' : 'text-danger-emphasis fw-semibold');
        if (text === 'fits') box.className = 'small mb-0 mt-2 text-success-emphasis';
    }
    function draw() {
        const places = sides().map(side => [side.dataset.at, side.dataset.at ? `${side.closest('[data-group]').querySelector('.redundancy-name').value}: ${side.dataset.label || side.dataset.name}` : form.dataset.side]);
        places.sort((a, b) => (a[0] !== '') - (b[0] !== ''));
        for (const side of sides()) for (const host of side.querySelectorAll('[data-host]')) {
            const select = host.querySelector('select');
            select.replaceChildren(...places.map(([value, name]) => new Option(name, value, value === side.dataset.at, value === side.dataset.at)));
        }
        for (const group of groups.children) {
            const [a, b, c] = group.querySelectorAll('[data-at]'), last = 'third' in group.dataset && c.querySelector('[data-host]') ? [c] : [];
            verdict([a], [b, ...last]);
            verdict([b], [a, ...last]);
            verdict([a, b], [c], c);
        }
        form.querySelector('[data-save]').hidden = !groups.children.length && !form.dataset.changed;
    }
    function changed() {
        form.dataset.changed = '1';
        draw();
        // the page's own warning about changes that are not saved listens for it
        form.dispatchEvent(new Event('input', {bubbles: true}));
    }
    function move(host, side) {
        if (side.contains(host)) return;
        side.querySelector('[data-hosts]').append(host);
        changed();
    }
    function mode(group, value) {
        group.dataset.mode = value;
        group.querySelector('[name^=mode-]').value = value;
        for (const button of group.querySelectorAll('[data-set-mode]')) button.setAttribute('aria-pressed', String(button.dataset.setMode === value));
    }

    form.addEventListener('change', event => {
        if (event.target.matches('.redundancy-host select')) {
            const host = event.target.closest('[data-host]');
            move(host, sides().find(side => side.dataset.at === event.target.value));
            host.querySelector('select').focus();
        } else if (event.target.matches('.redundancy-group input')) draw();
    });
    form.addEventListener('click', event => {
        const add = event.target.closest('[data-add]'), button = event.target.closest('[data-set-mode]');
        if (add) {
            if (groups.children.length >= Number(form.dataset.most)) return;
            const index = 1 + Math.max(-1, ...[...groups.children].map(group => Number(group.dataset.group)));
            if (index >= Number(form.dataset.most)) return;
            const copy = document.getElementById('redundancy-blank').content.firstElementChild.cloneNode(true);
            for (const node of [copy, ...copy.querySelectorAll('*')]) for (const attribute of [...node.attributes])
                if (attribute.value.includes('@')) node.setAttribute(attribute.name, attribute.value.replaceAll('@', index));
            if (groups.children.length) copy.querySelector('.redundancy-name').value += ` ${groups.children.length + 1}`;
            groups.append(copy);
            changed();
            copy.querySelector('.redundancy-name').select();
        } else if (button) {
            mode(button.closest('[data-group]'), button.dataset.setMode);
            changed();
        } else if (event.target.closest('[data-third-on]')) {
            event.target.closest('[data-group]').dataset.third = '';
            changed();
        } else if (event.target.closest('[data-third-off]')) {
            const group = event.target.closest('[data-group]');
            form.querySelector('.redundancy-loose [data-hosts]').append(...group.querySelectorAll('[data-name=C] [data-host]'));
            delete group.dataset.third;
            changed();
        } else if (event.target.closest('[data-remove]')) {
            const group = event.target.closest('[data-group]'), loose = form.querySelector('.redundancy-loose [data-hosts]');
            loose.append(...group.querySelectorAll('[data-host]'));
            group.remove();
            changed();
        }
    });
    let held = null;
    form.addEventListener('dragstart', event => {
        held = event.target.closest?.('[data-host]');
        if (held) event.dataTransfer.effectAllowed = 'move';
        held?.classList.add('is-held');
    });
    form.addEventListener('dragend', () => {
        held?.classList.remove('is-held');
        held = null;
        for (const side of sides()) side.classList.remove('is-over');
    });
    form.addEventListener('dragover', event => {
        const over = event.target.closest('[data-at]');
        if (held && over) event.preventDefault();
        for (const side of sides()) side.classList.toggle('is-over', Boolean(held) && side === over);
    });
    form.addEventListener('drop', event => {
        const side = event.target.closest('[data-at]');
        if (!held || !side) return;
        event.preventDefault();
        move(held, side);
    });
    draw();
})();
