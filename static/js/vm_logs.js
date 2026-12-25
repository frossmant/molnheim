// The Logs tab of a VM's page, also while a job holds the VM: the rows of the moment each time it is shown.
(() => {
    const tab = document.getElementById('logs-tab'), table = document.getElementById('logs_table');
    if (!tab || !table) return;
    const rows = table.tBodies[0];
    const words = table.dataset;
    function cell(text, classes = '') {
        const td = document.createElement('td');
        td.className = classes;
        td.textContent = text;  // a message holds names people chose (snapshots, disks, clones): text, never HTML
        return td;
    }
    function put(...cells) {
        const row = document.createElement('tr');
        row.append(...cells);
        return row;
    }
    function note(text) {
        const td = cell(text, 'text-body-secondary');
        td.colSpan = 4;
        rows.replaceChildren(put(td));
        return td;
    }
    async function load() {
        const waiting = note('');
        waiting.setAttribute('role', 'status');
        waiting.setAttribute('aria-label', words.loading);
        const grey = document.createElement('div');  // lines in the rows' place
        grey.className = 'skeleton';
        waiting.append(grey);
        try {
            const answer = await fetch(words.url, {headers: {'X-Requested-With': 'XMLHttpRequest'}});
            if (!answer.ok) throw new Error(answer.status);
            const logs = await answer.json();
            if (!logs.length) return void note(words.empty);
            rows.replaceChildren(...logs.map(log => {
                const vm = `VM ${words.name}: `;  // this page's VM: said once is enough
                const said = log.message.startsWith(vm) ? log.message.slice(vm.length) : log.message;
                const message = cell(said.charAt(0).toUpperCase() + said.slice(1), 'log-message stack-first');
                const result = cell('', 'stack-corner');
                const badge = document.createElement('span');
                badge.className = log.failed ? 'badge text-bg-danger' : 'badge text-bg-light border';
                badge.textContent = log.result;
                result.append(badge);
                const date = cell(localTime(new Date(log.at), 's'), 'small text-nowrap'), user = cell(log.user);
                date.dataset.label = words.date;
                user.dataset.label = words.user;
                return put(date, user, message, result);
            }));
        } catch {
            note(words.failed);
        }
    }
    tab.addEventListener('shown.bs.tab', load);
    if (tab.classList.contains('active')) load();  // opened by the page's address
})();
