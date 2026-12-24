(() => {
    const list = document.getElementById('tuning-list');
    async function check(panel, form) {
        const token = panel.token = {};
        panel.setAttribute('aria-busy', 'true');
        if (panel.dataset.failed) panelFeedback.loading(panelFeedback.notice(panel));
        try {
            const response = await fetch(panel.dataset.review, {
                method: form ? 'POST' : 'GET', body: form || undefined,
                signal: AbortSignal.timeout(30000), cache: 'no-store',
                headers: {'X-Requested-With': 'XMLHttpRequest'}
            });
            if (response.status === 401) sessionEnd();
            if (!response.ok || response.redirected) throw Error();
            const fragment = new DOMParser().parseFromString(await response.text(), 'text/html').querySelector('[data-findings]');
            if (!fragment) throw Error();
            if (panel.token === token) {
                delete panel.dataset.failed;
                panel.replaceChildren(fragment);
            }
        } catch {
            if (panel.token === token) {
                panel.dataset.failed = '1';
                // Only re-read after a lost POST. Never replay an acknowledgement.
                panelFeedback.failed(panelFeedback.notice(panel), () => check(panel),
                    form ? list.dataset.unconfirmed : list.dataset.error);
            }
        } finally {
            if (panel.token === token) panel.removeAttribute('aria-busy');
            if (!scanning || form) display();
            else if (!pending) pending = setTimeout(display, 200);
        }
    }
    // the VM's settings were open beside the list (vm_panel.js)
    list.addEventListener('vm-panel-closed', event => {
        const form = event.target.closest('form');
        const panel = (form?.origin || form)?.closest('[data-review]');
        event.preventDefault();
        if (event.detail.changed && panel) check(panel);
    });
    // Remediate: the change of one finding, in a dialog
    const dialog = document.getElementById('remediate-dialog');
    list.addEventListener('click', async event => {
        const button = event.target.closest('[data-remediate]');
        if (!button) return;
        const body = dialog.querySelector('.modal-body');
        document.getElementById('remediate-title').textContent = button.dataset.title;
        bootstrap.Modal.getOrCreateInstance(dialog).show();
        async function preview() {
            const notice = panelFeedback.notice(body);
            panelFeedback.loading(notice, body.dataset.reading);
            try {
                const page = await panelFeedback.fragment(button.dataset.remediate, 'body');
                if (!page.textContent.trim()) throw Error();
                if (notice.isConnected) body.replaceChildren(...page.childNodes);
            } catch {
                panelFeedback.failed(notice, preview, body.dataset.failed);
            }
        }
        preview();
    });

    // Remediate chosen: the findings ticked, each kind's all at once
    const batch = document.getElementById('remediate');
    const kinds = document.getElementById('remediate-kind');
    const boxes = () => Array.from(list.querySelectorAll('[name=finding]:enabled'));
    function count() {
        const all = boxes(), found = {};
        for (const box of all) found[box.dataset.kind] = (found[box.dataset.kind] || 0) + 1;
        for (const option of kinds.options) {
            if (!option.value) continue;
            option.hidden = option.disabled = !found[option.value];
            option.textContent = option.dataset.name + ' (' + (found[option.value] || 0) + ')';
        }
        batch.hidden = !all.length;
        const chosen = all.filter(box => box.checked).length;
        const submit = batch.querySelector('[type=submit]');
        if (submit) {
            submit.disabled = !chosen;
            document.getElementById('remediate-count').textContent = chosen;
        }
    }
    kinds.onchange = () => {
        for (const box of boxes()) if (box.dataset.kind === kinds.value) box.checked = true;
        kinds.value = '';
        count();
    };
    document.getElementById('remediate-none').onclick = () => {
        for (const box of boxes()) box.checked = false;
        count();
    };
    list.addEventListener('change', count);

    list.addEventListener('submit', event => {
        event.preventDefault();
        const data = new FormData(event.target);
        data.set('action', event.submitter.value);
        event.submitter.disabled = true;
        check((event.target.origin || event.target).closest('[data-review]'), data);
    });
    const panels = Array.from(list.querySelectorAll('[data-review]'));
    const muted = document.getElementById('show-muted');
    const status = document.getElementById('scan-status');
    let scanning = false;
    const groups = document.createElement('div');
    list.prepend(groups);
    const {bar, matches, accepts, report} = healthFilters;
    bar.addEventListener('filter', display);

    let pending;
    function display() {
        clearTimeout(pending);
        pending = null;
        // Move the original forms so a finding can only be submitted once.
        // A replaced review fragment takes its old forms with it.
        for (const form of groups.querySelectorAll('.finding')) {
            form.querySelector('[data-owner]').remove();
            form.anchor.replaceWith(form);
        }
        groups.replaceChildren();
        const grouped = document.getElementById('health-group').value === 'finding';
        const buckets = new Map();
        let total = 0, visible = 0;
        for (const panel of panels) {
            const card = panel.parentElement;
            const eligible = matches(card);
            let show = eligible && Boolean(panel.dataset.failed);
            const details = panel.querySelector('details');
            let restored = 0;
            for (const form of panel.querySelectorAll('form')) {
                const open = form.classList.contains('finding');
                if (!open && !muted.checked) continue;
                total++;
                form.hidden = !eligible || !accepts(form);
                const box = form.querySelector('[name=finding]');
                if (box) {
                    box.disabled = form.hidden;
                    if (form.hidden) box.checked = false;
                }
                if (form.hidden) continue;
                visible++;
                if (!open) restored++;
                if (!open || !grouped) {
                    show = true;
                    continue;
                }
                const title = form.dataset.title.split(' · ')[0];
                if (!buckets.has(title)) buckets.set(title, []);
                buckets.get(title).push(form);
                form.origin = form.parentElement;
                form.anchor = document.createComment('finding');
                form.before(form.anchor);
                const owner = card.querySelector('h2 a').cloneNode(true);
                owner.dataset.owner = '';
                owner.className = 'd-block fw-semibold';
                form.querySelector('div').prepend(owner);
            }
            if (details) {
                details.hidden = !restored;
                details.querySelector('summary').textContent = details.querySelector('summary').textContent.split(' · ')[0] + ' · ' + restored;
            }
            card.hidden = !show;
        }
        for (const [title, forms] of buckets) {
            const section = document.createElement('section');
            section.className = 'card mb-3';
            const header = document.createElement('h2');
            header.className = 'card-header h6 mb-0';
            header.textContent = title + ' · ' + forms.length;
            const body = document.createElement('div');
            body.className = 'card-body';
            body.append(...forms);
            section.append(header, body);
            groups.append(section);
        }
        report(visible, total);
        if (!scanning) {
            const errors = panels.filter(panel => panel.dataset.failed && matches(panel.parentElement)).length;
            status.textContent = status.dataset.time || '';
            if (errors) status.append(' · ' + list.dataset.error + ' (' + errors + ')');
        }
        count();
        document.getElementById('tuning-empty').hidden = scanning || visible > 0 || panels.some(p => !p.parentElement.hidden);
    }
    muted.onchange = display;
    async function refresh() {
        if (window.sessionEnded || scanning || document.hidden || list.querySelector('details[open], :focus, :checked') || document.querySelector('.modal.show')) return;
        scanning = true;
        let done = 0;
        const progress = () => panelFeedback.loading(status, status.dataset.label + ' ' + done + ' / ' + panels.length);
        progress();

        const queue = panels.slice();
        async function scan() {
            while (queue.length && !window.sessionEnded) {
                await check(queue.shift());
                done++;
                progress();
            }
        }
        await Promise.all([scan(), scan()]);
        scanning = false;
        panelFeedback.clear(status);

        status.dataset.time = window.sessionEnded ? list.dataset.error : localTime(new Date(), "t");

        display();
    }
    refresh();
    // while a remediation runs, what it fixed goes from the list soon
    setInterval(refresh, Number(list.dataset.every) * 1000);
    document.addEventListener('visibilitychange', refresh);
})();
