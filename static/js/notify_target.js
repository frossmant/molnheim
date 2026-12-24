// A notification target's form: the fields a choice asks for, and the events chosen by group or all at once.
(() => {
    const form = document.getElementById('target-form');
    const value = name => {
        const field = form.elements[name];
        return field ? (field.value ?? '') : '';
    };
    function fields() {
        // from the top down: a field asked for by one that is hidden is hidden too
        for (const row of form.querySelectorAll('[data-field]')) {
            const field = row.querySelector('[data-needs]');
            if (!field) continue;
            const asker = form.querySelector(`[name="${field.dataset.needs}"]`);
            row.hidden = Boolean(asker?.closest('[data-field]')?.hidden) || !field.dataset.needsValues.split(' ').includes(value(field.dataset.needs));
        }
    }
    const events = [...form.querySelectorAll('[name=events]')];
    function count() {
        document.getElementById('event-count').textContent = events.filter(box => box.checked).length + ' / ' + events.length;
        for (const all of form.querySelectorAll('[data-group]')) {
            const boxes = [...all.closest('fieldset').querySelectorAll('[name=events]')], on = boxes.filter(box => box.checked).length;
            all.checked = on === boxes.length;
            all.indeterminate = on > 0 && !all.checked;
        }
    }
    form.addEventListener('change', event => {
        if (event.target.matches('[data-group]')) {
            for (const box of event.target.closest('fieldset').querySelectorAll('[name=events]')) box.checked = event.target.checked;
        }
        fields();
        count();
    });
    for (const button of form.querySelectorAll('[data-events]')) {
        button.onclick = () => {
            const chosen = button.dataset.events.split(' ');
            for (const box of events) box.checked = button.dataset.events === '*' || chosen.includes(box.value);
            count();
        };
    }
    fields();
    count();
})();
