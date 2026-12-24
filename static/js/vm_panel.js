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
        document.getElementById('vm-panel-title').textContent = link.textContent.trim() + ' · ' + link.dataset.vmPanel;
        page.href = link.href;
        const frame = document.createElement('iframe');
        const address = new URL(link.href);
        address.searchParams.set('panel', '1');
        frame.title = link.textContent.trim() + ' · ' + link.dataset.vmPanel;
        frame.addEventListener('load', () => {
            loads++;
            body.removeAttribute('aria-busy');
            let inside;
            try { inside = frame.contentDocument?.body?.hasAttribute('data-panel'); } catch { /* not a page of ours */ }
            if (!inside) return location.assign(link.href);  // it went on to a page that is not shown here, such as the sign-in
            frame.contentWindow.focus();
        });
        frame.addEventListener('panel-close', close);
        body.setAttribute('aria-busy', 'true');
        frame.src = address.href;
        body.replaceChildren(frame);
        bootstrap.Modal.getOrCreateInstance(dialog).show(link);
    });
    dialog.addEventListener('hidden.bs.modal', () => {
        body.replaceChildren();
        if (opener.isConnected) opener.focus();
        opener.dispatchEvent(new CustomEvent('vm-panel-closed', {bubbles: true, detail: {changed: loads > 1}}));
    });
})();
