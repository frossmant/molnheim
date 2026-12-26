// The settings or another section of a VM, opened beside the list that names it (vm_panel.html): the VM's page
// itself, in a frame, without its menus. Closed, the list is where it was, and reads the VM again.
// The pages of Administration, of the backups' setup and restores, of a job and of the profile open the same way over
// any page and lead to each other there (.panel-pages): the page beneath is read again only after a form was sent, and a link to a page of
// another kind opens there. The next page takes the place of the one shown when it has come, so that nothing flickers.
(() => {
    const dialog = document.getElementById('vm-panel');
    const body = dialog.querySelector('.modal-body');
    const page = document.getElementById('vm-panel-page');
    const alone = document.getElementById('vm-panel-alone');  // the page shown, by itself
    let opener, loads, leaving, trail, under;
    const shown = () => body.querySelector('iframe:not(.coming)');
    const inside = frame => { try { return frame?.contentDocument?.body; } catch { return null; } };
    const unsaved = () => inside(shown())?.ownerDocument.defaultView.unsavedForms;
    function close() {
        leaving = true;
        bootstrap.Modal.getInstance(dialog)?.hide();
    }
    function guarded(then) {
        if (!unsaved()?.any()) return then();
        askUnsaved(dialog, () => { unsaved()?.forget(); then(); }, () => shown().contentWindow.focus());
    }
    // What a page in a frame asks for is done once its own script has ended: Safari leads the page beneath nowhere, and leaves
    // the panel open and empty, when that is asked for from a frame that is gone.
    // one that is still waited for after a while is not left empty
    let patience;
    const PATIENCE = 12000;
    new MutationObserver(() => {
        clearTimeout(patience);
        if (!body.hasAttribute('aria-busy')) return void body.querySelector('.panel-stuck')?.remove();
        patience = setTimeout(() => {
            if (body.querySelector('.panel-stuck') || !body.hasAttribute('aria-busy')) return;
            const told = document.getElementById('vm-panel-stuck').content.firstElementChild.cloneNode(true);
            told.querySelector('button').onclick = () => location.reload();
            body.append(told);
        }, PATIENCE);
    }).observe(body, {attributes: true, attributeFilter: ['aria-busy']});
    const later = work => event => setTimeout(work, 0, event);
    function made(title) {
        const frame = document.createElement('iframe');
        frame.title = title;
        frame.addEventListener('panel-close', later(event => event.detail?.discard ? close() : bootstrap.Modal.getInstance(dialog)?.hide()));
        frame.addEventListener('panel-back', later(() => {
            trail.pop();
            if (trail.length) pages(title, trail.at(-1));
            else close();
        }));
        frame.addEventListener('panel-changed', () => { loads = 2; });  // saved without a form sent (autosave.js)
        frame.addEventListener('panel-saved', later(event => {
            loads = 2;
            if (!event.detail?.goto) return close();
            body.setAttribute('aria-busy', 'true');
            frame.remove();
            location.assign(event.detail.goto);
        }));
        return frame;
    }
    // a frame of pages that lead to each other; address: the one it is sent to
    function pages(title, address) {
        const frame = made(title);
        const old = shown();
        let next = address;
        const place = new URL(address);
        place.searchParams.set('panel', '1');
        frame.classList.toggle('coming', Boolean(old));
        body.querySelector('iframe.coming')?.remove();  // another was asked for before it came
        frame.addEventListener('load', () => {
            const root = inside(frame);
            if (!root?.querySelector(':scope > .panel-pages')) return location.assign(next);  // it is not shown here, such as the sign-in
            if (old?.isConnected) {
                const menu = root.querySelector('.admin-menu'), was = inside(old)?.querySelector('.admin-menu');
                frame.classList.remove('coming');
                if (menu && was) menu.scrollTop = was.scrollTop;
                old.remove();
            }
            body.removeAttribute('aria-busy');
            const here = new URL(frame.contentWindow.location.href);
            here.searchParams.delete('panel');
            alone.href = next = here.href;
            if (trail.at(-1) !== here.href) trail.push(here.href);
            const heading = root.querySelector(':scope > .panel-pages').dataset.panelTitle;  // a page may lead to one of another panel
            document.getElementById('vm-panel-title').textContent = frame.title = heading;
            frame.contentWindow.focus();
            frame.contentDocument.addEventListener('click', event => {
                const link = event.target.closest('a[href]');
                if (!link || event.defaultPrevented || event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey
                    || link.target || 'direct' in link.dataset || link.hasAttribute('download') || link.getAttribute('href').startsWith('#')) return;
                const to = new URL(link.href);
                to.searchParams.delete('panel');
                if (to.origin !== location.origin) return;
                event.preventDefault();
                if (to.hash && to.href.split('#')[0] === here.href.split('#')[0]) return void (frame.contentWindow.location.hash = to.hash);
                const go = () => pages(title, to.href);
                if (link.closest('form') && link.classList.contains('btn')) {  // Cancel: another link may be clicked before the page comes
                    unsaved()?.forget();
                    go();
                } else guarded(go);
            });
            frame.contentDocument.addEventListener('submit', event => {
                if (event.target.method === 'post' && !event.defaultPrevented) loads = 2;
            });
        });
        frame.src = place.href;
        body.append(frame);
    }
    document.addEventListener('click', event => {
        const link = event.target.closest('a[data-vm-panel], a[data-admin-panel], a[data-own-panel]');
        if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        link.closest('dialog')?.close();  // the drawer of what goes on would lie over it
        // from a dialog of the page: that makes way, and comes back when the panel closes
        under = link.closest('.modal');
        bootstrap.Modal.getInstance(under)?.hide();
        opener = link;
        loads = 0;
        leaving = false;
        trail = [];
        const administration = 'adminPanel' in link.dataset, own = administration || 'ownPanel' in link.dataset;
        const name = link.dataset.panelName ?? link.textContent.trim();
        const title = administration ? dialog.dataset.administration : own ? link.dataset.ownPanel
            : [name, link.dataset.vmPanel].filter(Boolean).join(' · ');
        dialog.classList.toggle('pages-panel', own && link.dataset.panelSize !== 'small');
        dialog.classList.toggle('small-panel', link.dataset.panelSize === 'small');
        dialog.querySelector('.unsaved-bar')?.remove();
        alone.hidden = !own;
        alone.href = link.href;
        document.getElementById('vm-panel-title').textContent = title;
        page.href = link.href;
        page.hidden = own || 'panelName' in link.dataset || Boolean(document.getElementById('vm-summary'));  // the VM's page is the one beneath
        body.setAttribute('aria-busy', 'true');
        body.replaceChildren();
        if (own) pages(title, link.href);
        else {
            const frame = made(title);
            const address = new URL(link.href);
            let next = link.href;
            address.searchParams.set('panel', '1');
            frame.addEventListener('load', () => {
                body.removeAttribute('aria-busy');
                const root = inside(frame);
                if (!root?.hasAttribute('data-panel')) return location.assign(next);  // it went on to a page that is not shown here, such as the sign-in
                frame.contentDocument.addEventListener('click', event => {
                    const to = event.target.closest('a[href]');
                    if (to && !to.target && !to.getAttribute('href').startsWith('#')) next = to.href;
                });
                if (!root.hasAttribute('data-steps')) loads++;  // one of a form's steps changed nothing yet
                frame.contentWindow.focus();
            });
            frame.src = address.href;
            body.replaceChildren(frame);
        }
        bootstrap.Modal.getOrCreateInstance(dialog).show(link);
    });
    dialog.addEventListener('hide.bs.modal', event => {
        if (event.target !== dialog || leaving || !unsaved()?.any()) return;
        event.preventDefault();
        guarded(close);
    });
    dialog.addEventListener('hidden.bs.modal', () => {
        body.removeAttribute('aria-busy');
        body.replaceChildren();
        if (under && loads > 1) history.replaceState(history.state, '', '#' + under.id.replace('-dialog', ''));  // the page opens it again
        else if (under) bootstrap.Modal.getOrCreateInstance(under).show();
        if (opener.isConnected) opener.focus();
        const closed = new CustomEvent('vm-panel-closed', {bubbles: true, cancelable: true, detail: {changed: loads > 1}});
        if (opener.dispatchEvent(closed) && loads > 1) location.reload();  // a form was sent: what it changed may show here
    });
})();
