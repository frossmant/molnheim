// Which groups were unfolded, and how far the page was scrolled, is as it was after a VM was moved: one is often followed by another.
(() => {
    const KEY = 'molnheim-groups', folds = [...document.querySelectorAll('.rg-card[data-group] > .collapse')];
    if (!folds.length) return;
    let kept = {};
    try { kept = JSON.parse(sessionStorage.getItem(KEY)) || {}; } catch { /* as a first visit */ }
    const keep = change => {
        kept = {...kept, ...change};
        try { sessionStorage.setItem(KEY, JSON.stringify(kept)); } catch { /* not kept then */ }
    };
    const name = fold => fold.parentElement.dataset.group, open = new Set(kept.open);
    for (const fold of folds) {
        if (open.has(name(fold))) {
            const button = fold.parentElement.querySelector('.rg-toggle');
            fold.classList.add('show');
            button.classList.remove('collapsed');
            button.setAttribute('aria-expanded', 'true');
        }
        for (const [event, change] of [['shown', 'add'], ['hidden', 'delete']]) fold.addEventListener(`${event}.bs.collapse`, () => {
            open[change](name(fold));
            keep({open: [...open]});
        });
    }
    if (kept.at && Date.now() - kept.when < 20000) scrollTo({top: kept.at, behavior: 'instant'});
    keep({at: 0});
    document.addEventListener('molnheim:moving', () => keep({at: scrollY, when: Date.now()}));
    document.getElementById('redundancy').addEventListener('submit', () => keep({at: scrollY, when: Date.now()}));
})();
// The Availability page's VMs are dragged from one redundancy group to another, or out of all: onto a group's card, open or not. Their menus do the same.
(() => {
    const form = document.getElementById('rg-move');
    if (!form) return;
    const cards = [...document.querySelectorAll('.rg-card[data-group]')];
    let held = null;
    // where the one that is held may go: a group on its host, or none
    const takes = card => held && !card.contains(held) && (card.dataset.group ? held.dataset.to.split(' ').includes(card.dataset.group) : held.closest('[data-group]').dataset.group);
    document.addEventListener('dragstart', event => {
        held = event.target.closest?.('[data-vm]');
        if (!held) return;
        event.dataTransfer.effectAllowed = 'move';
        event.dataTransfer.setData('text/plain', held.querySelector('a').textContent.trim());
        held.classList.add('is-held');
        for (const card of cards) card.classList.toggle('may-take', Boolean(takes(card)));
    });
    document.addEventListener('dragend', () => {
        held?.classList.remove('is-held');
        held = null;
        for (const card of cards) card.classList.remove('may-take', 'is-over');
    });
    document.addEventListener('dragover', event => {
        const over = event.target.closest?.('.rg-card[data-group]');
        for (const card of cards) card.classList.toggle('is-over', card === over && Boolean(takes(card)));
        if (over && takes(over)) event.preventDefault();
    });
    document.addEventListener('drop', event => {
        const card = event.target.closest?.('.rg-card[data-group]');
        if (!card || !takes(card)) return;
        event.preventDefault();
        form.action = (card.dataset.group ? form.dataset.join : form.dataset.leave).replace(/0\/$/, held.dataset.vm + '/');
        form.elements.group.value = card.dataset.group;
        document.dispatchEvent(new Event('molnheim:moving'));
        form.submit();
    });
})();
