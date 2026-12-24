// The Needs attention list follows the jobs that work on its VMs: a finding shows its job as it runs, and goes
// once it no longer holds. Without one the list is read again twice a minute.
(() => {
    const EVERY = 5000, IDLE = 6;  // while a job runs; the turns skipped while none does
    let turns = 0;
    async function read() {
        const page = new DOMParser().parseFromString(await (await panelFetch(location.href)).text(), 'text/html');
        const list = document.getElementById('health-list'), fresh = page.getElementById('health-list');
        if (!fresh) return location.reload();  // nothing is left
        if (list.contains(document.activeElement) && document.activeElement !== document.body) return;  // about to be pressed
        const open = [...list.querySelectorAll('.health-group:has(> details[open])')].map(group => group.dataset.group);
        list.replaceChildren(...fresh.childNodes);
        for (const group of list.querySelectorAll('.health-group')) group.querySelector('details').open = open.includes(group.dataset.group);
        healthFilters.update();
    }
    pollWhileVisible(EVERY, () => {
        turns++;
        const wanted = document.querySelector('[data-working]') || turns % IDLE === 0;
        return wanted && !pageInUse() ? read() : Promise.resolve();
    }, () => {});
    document.getElementById('health-list').addEventListener('vm-panel-closed', event => {
        event.preventDefault();
        document.activeElement?.blur();
        read().catch(() => {});
    });
})();
