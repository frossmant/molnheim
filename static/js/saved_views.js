// The VM list's saved views: its search, state, tag, favorites, sorting, columns and rows a page, under a name.
// They are kept with the account (instances.views.saved_views); applying one presses the list's own controls.
(() => {
    const box = document.getElementById('saved-views');
    const table = document.querySelector('table[data-grid]');
    if (!box || !table) return;
    const search = document.getElementById('filter');
    const tools = document.getElementById(table.dataset.tools);
    const headings = [...table.tHead.rows[0].cells];
    const extra = headings.filter(cell => cell.hasAttribute('data-extra')).map(cell => cell.textContent.trim());
    const columns = () => [...tools.querySelectorAll('details label')].map(label => [label.textContent.trim(), label.querySelector('input')]);
    const pressed = id => document.getElementById(id)?.getAttribute('aria-pressed') === 'true';
    function read() {
        const sorted = headings.find(cell => cell.hasAttribute('aria-sort') && cell.getAttribute('aria-sort') !== 'none');
        return {
            search: search.value, state: document.getElementById('state-filter')?.value || '', tag: document.getElementById('tag-filter')?.value || '',
            restart: document.getElementById('restart-filter')?.value || '', power: document.getElementById('power-filter')?.value || '',
            favorites: pressed('favorites'), noticed: pressed('noticed'), rows: tools.querySelector('select').value,
            // those of the columns that are off until asked for
            shown: columns().filter(([name, input]) => input.checked && extra.includes(name)).map(([name]) => name),
            hidden: columns().filter(([, input]) => !input.checked).map(([name]) => name),
            sort: sorted ? [sorted.textContent.trim(), sorted.getAttribute('aria-sort')] : null,
        };
    }
    function press(group, value) {
        const pill = [...document.querySelectorAll(`#${group} [data-pill]`)].find(one => one.dataset.pill === value)
            || document.querySelector(`#${group} [data-pill=""]`);
        pill?.click();
    }
    function apply(view) {
        for (const [name, input] of columns()) {
            const shown = extra.includes(name) ? (view.shown || []).includes(name) : !(view.hidden || []).includes(name);
            if (input.checked !== shown) { input.checked = shown; input.dispatchEvent(new Event('change')); }
        }
        const rows = tools.querySelector('select');
        if ([...rows.options].some(option => option.value === view.rows)) { rows.value = view.rows; rows.dispatchEvent(new Event('change')); }
        for (const key of ['favorites', 'noticed']) if (pressed(key) !== Boolean(view[key])) document.getElementById(key)?.click();
        for (const [id, value] of [['restart-filter', view.restart || ''], ['power-filter', view.power || '']]) {
            const select = document.getElementById(id);
            if (select) select.value = [...select.options].some(option => option.value === value) ? value : '';
        }
        press('state-pills', view.state || '');
        press('tag-pills', view.tag || '');
        search.value = view.search || '';
        search.dispatchEvent(new Event('input'));
        const heading = view.sort && headings.find(cell => cell.textContent.trim() === view.sort[0]);
        for (let i = 0; heading && i < 2 && heading.getAttribute('aria-sort') !== view.sort[1]; i++) heading.click();
    }
    const saved = JSON.parse(document.getElementById('saved-views-data').textContent);
    box.hidden = false;
    box.addEventListener('click', event => {
        const button = event.target.closest('[data-view]');
        if (!button) return;
        apply(saved[Number(button.dataset.view)].view);
        box.querySelectorAll('[data-view]').forEach(other => other.classList.toggle('active', other === button));
    });
    const form = document.getElementById('save-view');
    form.addEventListener('submit', () => { form.elements.view.value = JSON.stringify(read()); });
})();
