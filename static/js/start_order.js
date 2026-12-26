// The start order of a cluster (power/order.html): VMs are dragged, or moved by a button, and get their numbers from where they are. Without this script the numbers are typed.
(() => {
    const form = document.getElementById('start-order');
    if (!form) return;
    const said = form.querySelector('[data-said]'), together = row => row.querySelector('[data-together]');
    const rows = list => [...list.querySelectorAll(':scope > li')];
    const place = row => row.querySelector('[name^="place-"]');
    function count(list) {
        let number = 0;
        rows(list).forEach((row, at) => {
            if (!at) together(row).checked = false;
            row.querySelector('[data-together-row]').hidden = !at;
            if (!together(row).checked) number++;
            place(row).value = row.querySelector('[data-number]').textContent = number;
            row.classList.toggle('is-together', together(row).checked);
        });
    }
    // next: the row that was below it. What it started together with stays so; between two that start together it joins them
    function moved(row, next) {
        const list = row.parentElement;
        if (!together(row).checked && next && together(next).checked) together(next).checked = false;
        together(row).checked = Boolean(row.nextElementSibling && together(row.nextElementSibling).checked);
        count(list);
        const values = {vm: row.dataset.vm, number: place(row).value};
        said.textContent = form.dataset.moved.replace(/%\((\w+)\)s/g, (_all, name) => values[name]);
        form.dispatchEvent(new Event('input', {bubbles: true}));  // the warning about what is not saved listens for it
    }
    for (const list of form.querySelectorAll('[data-order]')) {
        for (const row of rows(list)) {
            place(row).type = 'hidden';
            for (const part of row.querySelectorAll('[data-number], .so-steps')) part.hidden = false;
            row.classList.toggle('is-together', together(row).checked);
            row.querySelector('[data-back]').hidden = !row.querySelector('[data-remove]').checked;
        }
        if (rows(list).length) rows(list).forEach((row, at) => { row.querySelector('[data-together-row]').hidden = !at; });
        list.classList.add('is-live');
        let held = null, below = null;
        list.addEventListener('pointerdown', event => {  // not from a field or a button, where dragging marks text
            const row = event.target.closest('li');
            for (const one of rows(list)) one.draggable = one === row && !event.target.closest('input, button, a, .so-more');
        });
        list.addEventListener('dragstart', event => {
            held = event.target.closest?.('li');
            if (!held) return;
            below = held.nextElementSibling;
            event.dataTransfer.effectAllowed = 'move';
            event.dataTransfer.setData('text/plain', held.dataset.vm);
            held.classList.add('is-held');
        });
        list.addEventListener('dragover', event => {
            if (!held) return;
            event.preventDefault();
            const over = event.target.closest('li');
            if (!over || over === held) return;
            const box = over.getBoundingClientRect(), after = event.clientY > box.top + box.height / 2;
            const before = after ? over.nextElementSibling : over;
            if (before !== held && before !== held.nextElementSibling) list.insertBefore(held, before);
        });
        list.addEventListener('drop', event => held && event.preventDefault());
        list.addEventListener('dragend', () => {
            const row = held;
            held = null;
            row?.classList.remove('is-held');
            if (row && row.nextElementSibling !== below) moved(row, below);
        });
        list.addEventListener('click', event => {
            const button = event.target.closest('[data-step]');
            if (!button) return;
            const row = button.closest('li'), next = row.nextElementSibling, up = button.dataset.step === '-1';
            if (up ? !row.previousElementSibling : !next) return;
            if (up) row.previousElementSibling.before(row);
            else next.after(row);
            moved(row, next);
            button.focus();
        });
        list.addEventListener('change', event => {
            if (event.target.matches('[data-together]')) count(list);
            else if (event.target.matches('[data-remove]')) {
                const row = event.target.closest('li');
                row.classList.toggle('is-going', event.target.checked);
                row.querySelector('[data-back]').hidden = !event.target.checked;
            }
        });
        list.addEventListener('invalid', event => { event.target.closest('details').open = true; }, true);  // a wrong number is not hidden
    }
})();
