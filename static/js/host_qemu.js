(() => {
    const box = document.getElementById('host-qemu');
    async function load() {
        const notice = panelFeedback.notice(box);
        panelFeedback.loading(notice);
        try {
            box.replaceChildren(await panelFeedback.fragment(box.dataset.url, '.table-responsive', 60000));
        } catch {
            panelFeedback.failed(notice, load, box.dataset.failed);
        }
    }
    load();
})();
