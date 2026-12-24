// The settings or another section of a VM, opened beside the list that names it (vm_panel.html): the VM's page
// itself, in a frame, without its menus. Closed, the list is where it was, and reads the VM again.
(() => {
    const dialog = document.getElementById('vm-panel');
    const body = dialog.querySelector('.modal-body');
    const page = document.getElementById('vm-panel-page');
    let opener, loads;
    const close = () => bootstrap.Modal.getInstance(dialog)?.hide();
    document.getElementById('main').addEventListener('click', event => {
        const link = event.target.closest('a[data-vm-panel]');
        if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        opener = link;
        loads = 0;
        const name = link.dataset.panelName ?? link.textContent.trim();
        const title = [name, link.dataset.vmPanel].filter(Boolean).join(' · ');
        document.getElementById('vm-panel-title').textContent = title;
        page.href = link.href;
        page.hidden = 'panelName' in link.dataset || Boolean(document.getElementById('vm-summary'));  // the VM's page is the one beneath
        const frame = document.createElement('iframe');
        const address = new URL(link.href);
        address.searchParams.set('panel', '1');
        frame.title = title;
        frame.addEventListener('load', () => {
            body.removeAttribute('aria-busy');
            let inside;
            try { inside = frame.contentDocument?.body; } catch { /* not a page of ours */ }
            if (!inside?.hasAttribute('data-panel')) return location.assign(link.href);  // it went on to a page that is not shown here, such as the sign-in
            if (!inside.hasAttribute('data-steps')) loads++;  // one of a form's steps changed nothing yet
            frame.contentWindow.focus();
        });
        frame.addEventListener('panel-close', close);
        frame.addEventListener('panel-saved', event => {
            loads = 2;
            if (!event.detail?.goto) return close();
            body.setAttribute('aria-busy', 'true');
            frame.remove();
            location.assign(event.detail.goto);
        });
        body.setAttribute('aria-busy', 'true');
        frame.src = address.href;
        body.replaceChildren(frame);
        bootstrap.Modal.getOrCreateInstance(dialog).show(link);
    });
    dialog.addEventListener('hidden.bs.modal', () => {
        body.replaceChildren();
        if (opener.isConnected) opener.focus();
        const closed = new CustomEvent('vm-panel-closed', {bubbles: true, cancelable: true, detail: {changed: loads > 1}});
        if (opener.dispatchEvent(closed) && loads > 1) location.reload();  // a form was sent: what it changed may show here
    });
})();
