// The sides of a redundancy group (computes/redundancy_board.html). On each page: whether the others have room for a side that is lost. Where a group is
// made or changed, its hosts are also moved: dragged, or selected and put in a square, or with the arrow keys. The server checks it, VM by VM, when it is saved.
(() => {
    const OWN = 1048576;  // KiB of memory left to a host
    const fill = (text, values) => text.replace(/%\((\w+)\)s/g, (all, name) => values[name] ?? all);
    const size = kib => new Intl.NumberFormat(document.documentElement.lang, {maximumFractionDigits: 0}).format(Math.max(0, kib) / OWN) + ' GiB';
    const inside = sides => sides.flatMap(side => [...side.querySelectorAll('[data-host]')]);
    const number = (host, name) => Number(host.dataset[name] || 0);

    for (const board of document.querySelectorAll('[data-board]')) {
        const [a, b, c] = ['a', 'b', 'c'].map(name => board.querySelector(`[data-side="${name}"]`)), loose = board.querySelector('[data-side=""]'), form = board.closest('form');
        const third = () => 'third' in board.dataset;
        const pool = () => board.dataset.mode === 'pool', list = form?.querySelector('[data-vms]');
        // the VMs of a host that would start again: as they are, or as the form has them now
        const keeps = () => form?.elements.room?.value === 'on';  // room is kept for those that are off too
        const needs = (host, off = keeps(), on = true) => {
            const rows = list?.querySelector(`[data-of="${host.dataset.host}"]`);
            if (!rows) return (on ? number(host, 'need') : 0) + number(host, 'held');
            const all = form.elements.vms.value === 'all';
            return [...rows.querySelectorAll('[data-need]')].filter(row => ('off' in row.dataset ? off : on)).filter(row => all ? !('stays' in row.dataset) : row.firstElementChild.checked).reduce((sum, row) => sum + number(row, 'need'), 0);
        };
        const kept = host => needs(host, keeps(), false);  // of those that are off, where they are
        // other: what the other groups on the host keep there
        const free = host => Math.max(0, number(host, 'size') - number(host, 'used') - kept(host) - number(host, 'other') - OWN);
        const room = sides => inside(sides).reduce((sum, host) => sum + free(host), 0);

        function verdict(lost, others, into) {
            const box = into?.querySelector('[data-verdict]'), hosts = inside(lost), need = hosts.reduce((sum, host) => sum + needs(host), 0);
            if (!box) return;
            box.textContent = '';
            box.className = 'rg-verdict';
            if (others.length > 1 && need <= room(others.slice(0, 1))) others = others.slice(0, 1);  // the DR site only where the other side is too small
            const there = inside(others);
            if (!hosts.length || !there.length) return;
            const known = [...hosts, ...there].every(host => host.dataset.size), left = room(others);
            if (known && !need) return;
            box.textContent = fill(known ? board.dataset[lost.length > 1 ? need <= left ? 'bothFits' : 'bothShort' : need <= left ? 'fits' : 'short'] : board.dataset.unknown,
                {other: others.map(side => side.dataset.side.toUpperCase()).join(' + '), need: size(need), free: size(left)});
            box.classList.toggle('is-fine', known && need <= left);
            box.classList.toggle('is-short', known && need > left);
        }
        function one() {  // of a group without sides any host may be lost
            const box = a.querySelector('[data-verdict]'), hosts = inside([a]);
            box.textContent = '';
            box.className = 'rg-verdict';
            if (hosts.length < 2) return;
            const known = hosts.every(host => host.dataset.size), all = room([a]);
            const tight = hosts.filter(host => needs(host) > all - free(host)).map(host => host.querySelector('.rg-host-name').textContent.trim());
            if (known && !hosts.some(needs)) return;
            box.textContent = known ? fill(board.dataset[tight.length ? 'poolShort' : 'poolFits'], {hosts: tight.join(', ')}) : board.dataset.unknown;
            box.classList.toggle('is-fine', known && !tight.length);
            box.classList.toggle('is-short', known && tight.length > 0);
        }
        function draw() {
            const last = third() && inside([c]).length ? [c] : [];
            if (pool()) one();
            else {
                verdict([a], [b, ...last], a);
                verdict([b], [a, ...last], b);
                if (third()) verdict([a, b], [c], c);
            }
            const word = board.closest('.rg-card')?.querySelector('[data-room-word]');  // of a group that is folded
            if (word) {
                const told = [...board.querySelectorAll('[data-verdict]')].filter(box => box.textContent), short = told.find(box => box.classList.contains('is-short'));
                const fine = told.length && told.every(box => box.classList.contains('is-fine'));
                word.textContent = short ? short.textContent : fine ? word.dataset.fine : told[0]?.textContent ?? '';
                word.className = short ? 'text-warning-emphasis' : fine ? 'text-success-emphasis' : '';
            }
            for (const row of form?.querySelectorAll('[data-when]') ?? [])
                row.hidden = pool() || (row.dataset.when === 'third' ? !third() : inside([a]).length < 2 && inside([b]).length < 2);
            const none = form?.querySelector('[data-vms-none]');
            if (none && !list) none.hidden = form.elements.vms.value !== 'chosen';
            if (!list) return;
            const placed = new Set(inside([a, b, ...last]).map(host => host.dataset.host)), chosen = form.elements.vms.value === 'chosen';
            for (const rows of list.children) rows.hidden = !placed.has(rows.dataset.of);
            list.hidden = !chosen || !placed.size;
            form.querySelector('[data-vms-find]')?.classList.toggle('d-none', list.hidden);
            form.querySelector('[data-vms-none]').hidden = !chosen || placed.size > 0;
            form.querySelector('[data-vms-empty]').hidden = !chosen || !placed.size || Boolean(list.querySelector('div:not([hidden]) input:checked'));
            left(last);
        }
        // how much more of each host's VMs the others have room for, and which of those not chosen are too big for it
        function left(last) {
            for (const rows of list.children) {
                const at = board.querySelector(`[data-host="${rows.dataset.of}"]`), side = at?.closest('[data-side]'), told = rows.querySelector('[data-left]');
                const others = side === a ? [b, ...last] : side === b ? [a, ...last] : [], hosts = pool() ? inside([a]) : inside(others);
                const known = at && hosts.length > (pool() ? 1 : 0) && [...inside([side]), ...hosts].every(host => host.dataset.size);
                const own = free;
                const more = !known ? null : pool() ? room([a]) - own(at) - needs(at) : room(others) - inside([side]).reduce((sum, host) => sum + needs(host), 0);
                told.textContent = known ? more > 0 ? fill(told.dataset.left, {size: size(more)}) : told.dataset.full : '';
                for (const row of rows.querySelectorAll('[data-need]')) {
                    const over = known && !row.firstElementChild.checked && !('stays' in row.dataset) && !('off' in row.dataset && !keeps()) && number(row, 'need') > more;
                    row.classList.toggle('no-room', over);
                    row.title = over ? told.dataset.over : '';
                }
            }
        }
        draw();
        if (!loose) continue;
        const find = form.querySelector('[data-vms-find]');
        if (find && list.querySelectorAll('label').length > 8) {
            find.hidden = false;
            find.addEventListener('input', event => {
                event.stopPropagation();  // looking for one changes nothing
                for (const row of list.querySelectorAll('label')) row.hidden = !row.textContent.toLowerCase().includes(find.value.trim().toLowerCase());
            });
            find.addEventListener('keydown', event => { if (event.key === 'Enter') event.preventDefault(); });
        }

        let picked = null, held = null;
        const squares = () => pool() ? [loose, a] : [loose, a, b, ...(third() ? [c] : [])];
        const said = board.querySelector('[data-said]');
        function changed() {
            draw();
            form.dispatchEvent(new Event('input', {bubbles: true}));  // the warning about what is not saved listens for it
        }
        function pick(host) {
            picked?.setAttribute('aria-pressed', 'false');
            picked = host === picked ? null : host;
            picked?.setAttribute('aria-pressed', 'true');
            board.classList.toggle('is-picking', Boolean(picked));
        }
        function move(host, side) {
            if (side.contains(host)) return;
            side.querySelector('.rg-hosts').append(host);
            host.querySelector('input').value = side.dataset.side;
            said.textContent = fill(board.dataset.moved, {host: host.querySelector('.rg-host-name').textContent.trim(), side: side.dataset.side.toUpperCase() || board.dataset.loose});
            changed();
        }
        board.addEventListener('redraw', draw);
        board.addEventListener('click', event => {
            const host = event.target.closest('[data-host]'), side = event.target.closest('[data-side]');
            if (event.target.closest('[data-third-on]')) {
                board.dataset.third = '';
                changed();
            } else if (event.target.closest('[data-third-off]')) {
                if (picked && c.contains(picked)) pick(picked);
                for (const host of inside([c])) move(host, loose);
                delete board.dataset.third;
                changed();
            } else if (picked && side && !side.contains(picked)) {
                const host = picked;
                pick(host);
                move(host, side);
                host.focus();
            } else if (host) pick(host);
        });
        board.addEventListener('keydown', event => {
            const host = event.target.closest('[data-host]');
            if (!host || event.target !== host) return;
            const step = {ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1}[event.key];
            if (event.key === 'Enter' || event.key === ' ') pick(host);
            else if (step) {
                const all = squares(), next = all[all.findIndex(side => side.contains(host)) + step];
                if (next) move(host, next);
                host.focus();
            } else return;
            event.preventDefault();
        });
        board.addEventListener('dragstart', event => {
            held = event.target.closest?.('[data-host]');
            if (!held) return;
            if (picked) pick(picked);
            event.dataTransfer.effectAllowed = 'move';
            event.dataTransfer.setData('text/plain', held.querySelector('.rg-host-name').textContent.trim());
            held.classList.add('is-held');
        });
        board.addEventListener('dragend', () => {
            held?.classList.remove('is-held');
            held = null;
            for (const side of squares()) side.classList.remove('is-over');
        });
        board.addEventListener('dragover', event => {
            const over = event.target.closest('[data-side]');
            if (held && over) event.preventDefault();
            for (const side of squares()) side.classList.toggle('is-over', Boolean(held) && side === over);
        });
        board.addEventListener('drop', event => {
            const side = event.target.closest('[data-side]');
            if (!held || !side) return;
            event.preventDefault();
            move(held, side);
        });
        form.addEventListener('change', event => {
            if (event.target.name === 'mode') {
                board.dataset.mode = event.target.value;
                if (pool()) for (const host of inside([b, c])) move(host, a);  // it has one side
            }
            draw();
        });
    }
})();
// what is folded in under "When something fails", in one line
(() => {
    const box = document.querySelector('[data-fails]'), form = box?.closest('form'), short = box?.querySelector('[data-fails-short]');
    if (!box) return;
    const lower = text => text.charAt(0).toLocaleLowerCase() + text.slice(1);
    const draw = () => {
        const {on_crash, on_hang, lost_after, failback} = form.elements, says = select => select.selectedOptions[0].text;
        short.textContent = [form.querySelector(`label[for=${on_crash.id}]`).textContent + ': ' + lower(says(on_crash)), form.querySelector(`label[for=${on_hang.id}]`).textContent + ': ' + lower(says(on_hang)),
            short.dataset.lost.replace('%(minutes)s', lost_after.value), failback.checked && short.dataset.back].filter(Boolean).join(' · ');
    };
    form.addEventListener('change', draw);
    box.addEventListener('invalid', () => { box.open = true; }, true);  // a wrong number is not hidden
    draw();
})();
