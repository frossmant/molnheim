// The form of a Health rule: its conditions, a row each, kept in one field as JSON; the value of its change; and Try the rule.
(() => {
    const catalog = JSON.parse(document.getElementById('rule-catalog').textContent);
    const {words, ops, actions} = catalog;
    const fields = new Map(catalog.fields.map(field => [field.id, field]));
    const form = document.getElementById('rule-form');
    const store = form.elements.conditions;
    const each = document.getElementById('id_each');
    const rows = document.getElementById('rule-conditions');

    const fits = entry => ['vm', 'any', each.value].includes(entry.each);
    function select(options, value, label) {
        const box = document.createElement('select');
        box.className = 'form-select';
        box.setAttribute('aria-label', label);
        for (const [id, name] of options) box.add(new Option(name, id, false, id === value));
        return box;
    }
    function input(type, value, label, hint) {
        const box = document.createElement('input');
        box.type = type;
        box.className = 'form-control';
        box.value = value ?? '';
        box.setAttribute('aria-label', label);
        if (hint) box.placeholder = box.title = hint;
        return box;
    }
    function fieldSelect(value) {
        const box = select([], '', words.field);
        for (const scope of ['vm', each.value, 'any']) {
            const found = catalog.fields.filter(field => field.each === scope);
            if (scope === 'vm' && box.children.length || !found.length || box.querySelector(`[data-scope="${scope}"]`)) continue;
            const group = document.createElement('optgroup');
            group.dataset.scope = scope;
            group.label = catalog.each[scope] || 'XML';
            for (const field of found) group.append(new Option(field.label, field.id, false, field.id === value));
            box.append(group);
        }
        return box;
    }
    // the control of a condition's value; its .read gives the value as the server takes it
    function valueOf(field, op, value) {
        const box = document.createElement('div');
        if (op === 'set' || op === 'unset') {
            box.read = () => null;
        } else if (field.kind === 'number') {
            const number = input('number', value, words.value);
            number.min = 0;
            number.step = 'any';
            number.required = true;
            box.className = 'input-group';
            box.append(number);
            if (field.unit) box.append(Object.assign(document.createElement('span'), {className: 'input-group-text', textContent: field.unit}));
            box.read = () => number.value;
        } else if (field.kind === 'bool') {
            const choice = select([['true', words.yes], ['false', words.no]], String(value ?? true), words.value);
            box.append(choice);
            box.read = () => choice.value === 'true';
        } else if (field.kind === 'choice') {
            box.className = 'd-flex flex-wrap gap-3 pt-2';
            for (const name of field.choices) {
                const label = Object.assign(document.createElement('label'), {className: 'form-check-label'});
                const check = Object.assign(document.createElement('input'), {type: 'checkbox', className: 'form-check-input me-1', value: name});
                check.checked = Array.isArray(value) && value.includes(name);
                label.append(check, name);
                box.append(label);
            }
            box.read = () => [...box.querySelectorAll(':checked')].map(check => check.value);
        } else {
            const text = input('text', Array.isArray(value) ? value.join(', ') : '', words.value, words.several);
            text.required = true;
            box.append(text);
            box.read = () => text.value.split(',').map(part => part.trim()).filter(Boolean);
        }
        return box;
    }
    function draw(row, condition) {
        const field = fields.get(condition.field) || fields.values().next().value;
        const known = ops[field.kind];
        const op = known.some(([id]) => id === condition.op) ? condition.op : known[0][0];
        const what = fieldSelect(field.id), how = select(known, op, words.op), value = valueOf(field, op, condition.value);
        const remove = Object.assign(document.createElement('button'), {type: 'button', className: 'btn btn-outline-secondary', title: words.remove});
        remove.setAttribute('aria-label', words.remove);
        remove.append(Object.assign(document.createElement('i'), {className: 'bi bi-x-lg', ariaHidden: 'true'}));
        remove.onclick = () => { row.remove(); document.getElementById('rule-add').focus(); };
        const path = field.id === 'xml' ? input('text', condition.path, words.path, words.path) : null;
        if (path) { path.classList.add('rule-path'); path.required = true; }
        row.read = () => ({field: what.value, op: how.value, value: value.read(), ...(path ? {path: path.value} : {})});
        what.onchange = () => { draw(row, {field: what.value}); row.querySelector('select').focus(); };
        how.onchange = () => { draw(row, row.read()); row.querySelectorAll('select')[1].focus(); };
        row.replaceChildren(what, how, value, remove, ...(path ? [path] : []));
    }
    function add(condition) {
        const row = document.createElement('div');
        row.className = 'rule-condition';
        draw(row, condition);
        rows.append(row);
        return row;
    }
    const read = () => [...rows.children].map(row => row.read());
    let first = [];
    try { first = JSON.parse(store.value || '[]'); } catch { /* a form sent back with none */ }
    for (const condition of Array.isArray(first) && first.length ? first : [{}]) add(condition);
    document.getElementById('rule-add').onclick = () => add({}).querySelector('select').focus();

    const action = document.getElementById('id_action');
    const wanted = document.getElementById('rule-wanted');
    let now = document.getElementById('wanted-now').value;
    function drawAction() {
        for (const option of action.options) option.hidden = option.disabled = !fits(actions[option.value]);
        if (action.selectedOptions[0]?.disabled) action.value = '';
        const kind = actions[action.value].wanted;
        wanted.hidden = !kind;
        const box = !kind ? null : Array.isArray(kind) ? select(kind.map(name => [name, name || words.auto]), now, words.value)
            : kind === 'number' ? input('number', now, words.value) : input('text', now, words.value, words.xml);
        if (box) { box.name = 'wanted'; box.id = 'id_wanted'; box.required = !Array.isArray(kind); }
        wanted.lastElementChild.replaceChildren(...(box ? [box] : []));
        now = '';
    }
    action.onchange = drawAction;
    each.addEventListener('change', () => {
        const kept = read().filter(condition => fits(fields.get(condition.field)));
        rows.replaceChildren();
        for (const condition of kept.length ? kept : [{}]) add(condition);
        drawAction();
    });
    drawAction();

    form.addEventListener('submit', () => { store.value = JSON.stringify(read()); });
    document.getElementById('rule-test').onclick = async event => {
        const button = event.currentTarget, found = document.getElementById('rule-found');
        store.value = JSON.stringify(read());
        button.disabled = true;
        panelFeedback.loading(found);
        try {
            const response = await fetch(form.dataset.test, {method: 'POST', body: new FormData(form), signal: AbortSignal.timeout(60000),
                headers: {'X-Requested-With': 'XMLHttpRequest'}});
            if (response.status === 401) sessionEnd();
            const page = new DOMParser().parseFromString(await response.text(), 'text/html').querySelector('[data-test]');
            if (!response.ok || !page) throw Error();
            found.replaceChildren(page);
        } catch {
            found.textContent = form.dataset.failed;
        }
        button.disabled = false;
    };
})();
