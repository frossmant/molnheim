// Back up from the list of VMs: one by its button, or those chosen, each a job of its own to the target chosen
// above the list. While a backup waits or runs the list is read again, so its row follows it.
(() => {
    const bar = document.getElementById('backup-now');
    const list = document.getElementById('backup-coverage');
    const target = document.getElementById('backup-to');
    if (!bar || !target) return;
    const all = document.getElementById('backup-all');
    const many = document.getElementById('backup-chosen');
    const schedule = document.getElementById('schedule-chosen'), floating = document.getElementById('chosen-vms');
    const body = list.querySelector('tbody');
    const boxes = () => [...body.querySelectorAll('[data-choose]')].filter(box => !box.closest('tr').hidden);
    const button = box => box.closest('tr').querySelector('[data-back-up]');
    try {
        const kept = localStorage.getItem('molnheim-backup-target');
        if ([...target.options].some(option => option.value === kept)) target.value = kept;
    } catch { /* no storage: the first target */ }

    function draw() {
        for (const each of body.querySelectorAll('[data-back-up]')) {
            each.disabled = each.hasAttribute('aria-busy') || !each.dataset.targets.split(' ').includes(target.value);
            each.title = each.disabled && !each.hasAttribute('aria-busy') ? bar.dataset.elsewhere : '';
        }
        const shown = boxes(), chosen = shown.filter(box => box.checked);
        const ready = chosen.filter(box => button(box) && !button(box).disabled).length;
        many.disabled = !ready;
        floating.hidden = !chosen.length;  // what is done with several, while some are chosen
        floating.querySelector('[data-count]').textContent = chosen.length;
        document.getElementById('chosen-why').hidden = Boolean(ready) || !chosen.some(box => button(box));
        all.checked = shown.length > 0 && chosen.length === shown.length;
        all.indeterminate = chosen.length > 0 && !all.checked;
    }
    function key() {  // the same request twice is one backup
        return [...crypto.getRandomValues(new Uint8Array(16))].map(byte => byte.toString(16).padStart(2, '0')).join('');
    }
    function say(row, text, url) {
        row.querySelector('[data-said]')?.remove();
        const said = document.createElement(url ? 'a' : 'div');
        said.dataset.said = '';
        said.className = 'small text-wrap' + (url ? '' : ' text-danger');
        if (url) said.href = url;
        said.textContent = text;
        row.lastElementChild.append(said);
    }
    async function backUp(each) {
        const row = each.closest('tr');
        each.setAttribute('aria-busy', 'true');
        each.disabled = true;
        const data = new FormData();
        data.set('target', target.value);
        data.set('frozen', 'auto');
        data.set('submission_key', key());
        try {
            const response = await fetch(each.dataset.backUp, {method: 'POST', body: data, redirect: 'error', signal: AbortSignal.timeout(30000),
                headers: {'Accept': 'application/json', 'X-Requested-With': 'XMLHttpRequest', 'X-CSRFToken': bar.dataset.token}});
            if (response.status === 401) sessionEnd();
            const answer = await response.json();
            if (response.status !== 202) throw answer.error || bar.dataset.failed;
            row.dataset.working = '';
            row.querySelector('[data-choose]').checked = false;
            each.hidden = true;
            say(row, bar.dataset.queued, answer.url);
        } catch (error) {
            say(row, typeof error === 'string' ? error : bar.dataset.failed);
        }
        each.removeAttribute('aria-busy');
        draw();
    }
    body.addEventListener('click', event => {
        const each = event.target.closest('[data-back-up]');
        if (each) backUp(each);
    });
    many.onclick = () => {
        const chosen = boxes().filter(box => box.checked && button(box) && !button(box).disabled);
        const review = document.createElement('ul');
        review.className = 'mt-2 mb-0';
        for (const box of chosen) review.append(Object.assign(document.createElement('li'), {textContent: box.closest('tr').cells[1].querySelector('a').textContent}));
        confirmAction(many.dataset.title, bar.dataset.question, false, async () => {
            for (const box of chosen) if (box.isConnected && button(box)) await backUp(button(box));
        }, many, review);
    };
    schedule.onclick = () => {
        const link = document.createElement('a');  // beside the list (vm_panel.js)
        link.href = bar.dataset.schedule + '?' + new URLSearchParams(boxes().filter(box => box.checked).map(box => ['vm', box.value]));
        link.dataset.ownPanel = bar.dataset.title;
        schedule.after(link);
        link.click();
        link.remove();
    };
    target.onchange = () => {
        try { localStorage.setItem('molnheim-backup-target', target.value); } catch { /* for this visit only */ }
        draw();
    };
    all.onchange = () => {
        for (const box of boxes()) box.checked = all.checked;
        draw();
    };
    document.getElementById('choose-none').onclick = () => {
        for (const box of boxes()) box.checked = false;
        draw();
        all.focus();
    };
    body.addEventListener('change', draw);
    list.addEventListener('drawn', draw);

    // what runs is read again; the boxes ticked stay so
    pollWhileVisible(5000, async () => {
        if (!body.querySelector('[data-working]') || body.querySelector('[aria-busy], .dropdown-menu.show') || document.querySelector('.modal.show')) return;
        const page = new DOMParser().parseFromString(await (await panelFetch(location.href)).text(), 'text/html');
        const fresh = page.querySelector('#backup-coverage tbody');
        if (!fresh) return;
        const ticked = new Set(boxes().filter(box => box.checked).map(box => box.value));
        const refused = [...body.querySelectorAll('[data-said].text-danger')].map(said => [said.closest('tr').id, said]);
        body.replaceChildren(...fresh.childNodes);
        list.querySelector('[data-figures]').replaceWith(page.querySelector('#backup-coverage [data-figures]'));
        for (const [row, said] of refused) document.getElementById(row)?.lastElementChild.append(said);
        for (const box of body.querySelectorAll('[data-choose]')) box.checked = ticked.has(box.value);
        list.dispatchEvent(new Event('read-again'));
        draw();
    }, () => {});
    draw();
})();
