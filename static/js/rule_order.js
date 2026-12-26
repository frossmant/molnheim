// The redundancy rules of a cluster (computes/availability.html): dragged into order, which is kept at once. The buttons do the same without it.
(() => {
    const list = document.querySelector('[data-rule-order]'), form = document.getElementById('rule-order');
    if (!list || !form) return;
    const rows = () => [...list.querySelectorAll(':scope > li')];
    const order = () => rows().map(row => row.dataset.rule).join(',');
    let held = null, before = order();
    list.addEventListener('pointerdown', event => {
        for (const row of rows()) row.draggable = rows().length > 1 && row === event.target.closest('li') && !event.target.closest('a, button');
    });
    list.addEventListener('dragstart', event => {
        held = event.target.closest?.('li');
        if (!held) return;
        before = order();
        event.dataTransfer.effectAllowed = 'move';
        event.dataTransfer.setData('text/plain', held.dataset.rule);
        held.classList.add('is-held');
    });
    list.addEventListener('dragover', event => {
        const over = held && event.target.closest('li');
        if (held) event.preventDefault();
        if (!over || over === held) return;
        const box = over.getBoundingClientRect(), next = event.clientY > box.top + box.height / 2 ? over.nextElementSibling : over;
        if (next !== held && next !== held.nextElementSibling) list.insertBefore(held, next);
    });
    list.addEventListener('drop', event => held && event.preventDefault());
    list.addEventListener('dragend', () => {
        if (!held) return;
        held.classList.remove('is-held');
        held = null;
        if (order() === before) return;
        form.elements.order.value = order();
        form.submit();
    });
})();
