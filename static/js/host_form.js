// A host's form: the sites and clusters of the organization chosen.
(() => {
    const form = document.getElementById('host-form');
    const organization = document.getElementById('host-organization'), site = document.getElementById('host-site');
    const cluster = document.getElementById('id_placement'), none = document.getElementById('host-no-cluster');
    cluster.required = true;
    const all = new Map([site, cluster].map(select => [select, [...select.options].slice(1)]));
    for (const option of all.get(cluster)) option.textContent = option.dataset.name;  // its path is chosen above it
    // only those that are of what was chosen before; the only one there is is chosen
    function narrow(select, fits, ready) {
        const before = select.selectedOptions[0], found = ready ? all.get(select).filter(fits) : [];
        select.replaceChildren(select.options[0], ...found);
        select.disabled = !found.length;
        select.options[0].selected = true;
        const keep = found.includes(before) ? before : found.length === 1 ? found[0] : null;
        if (keep) keep.selected = true;
    }
    function places() {
        const mine = option => option.dataset.organization === organization.value;
        narrow(site, mine, organization.value);
        narrow(cluster, option => mine(option) && option.dataset.site === site.value, site.value);
        none.hidden = !site.value || !cluster.disabled;
    }
    organization.addEventListener('change', places);
    site.addEventListener('change', places);
    places();

    const tryBmc = document.getElementById('try-bmc'), findBmc = document.getElementById('find-bmc'), answer = document.getElementById('bmc-answer');
    async function ask(button, names) {
        const body = new FormData();
        for (const name of names) body.append(name, form.elements[name].value);
        button.disabled = true;
        answer.textContent = '…';
        answer.className = 'small';
        let told = {ok: false, text: tryBmc.dataset.lost};
        try {
            const response = await fetch(button.dataset.url, {method: 'POST', body});
            if (response.ok) told = await response.json();
        } catch { /* told as not answering */ }
        answer.textContent = told.text;
        answer.className = `small ${told.ok ? 'text-success-emphasis' : 'text-danger-emphasis'}`;
        button.disabled = false;
        return told;
    }
    tryBmc.addEventListener('click', () => ask(tryBmc, ['csrfmiddlewaretoken', 'bmc_address', 'bmc_login', 'bmc_password']));
    async function findIt(alone) {
        const told = await ask(findBmc, ['csrfmiddlewaretoken', 'hostname', 'login']);
        if (!told.ok) return;
        const address = form.elements.bmc_address, login = form.elements.bmc_login;
        if (alone && address.value) return;  // written meanwhile
        if (address.value.trim() !== told.address) address.value = told.address;
        if (!login.value && told.login) login.value = told.login;
        if (!alone && !form.elements.bmc_password.value) form.elements.bmc_password.focus();
    }
    if (findBmc) {  // not for the panel's own machine
        findBmc.addEventListener('click', () => findIt(false));
        // by itself too, once for each host address, when the fields are looked at and the address is not written yet
        const more = findBmc.closest('details'), asked = new Set();
        function findAlone() {
            const host = form.elements.hostname.value.trim();
            if (!more.open || findBmc.disabled || !host || form.elements.bmc_address.value || asked.has(host)) return;
            asked.add(host);
            findIt(true);
        }
        more.addEventListener('toggle', findAlone);
        form.elements.hostname.addEventListener('change', findAlone);
        findAlone();
    }

    const readKey = document.getElementById('read-key');
    if (readKey) {
        const part = id => document.getElementById(id), said = part('key-answer'), shown = part('key-shown'), trustKey = part('trust-key'), replaceKey = part('replace-key');
        let approved = '';
        function tell(ok, text) {
            said.textContent = text;
            said.className = ok ? 'text-success-emphasis' : 'text-danger-emphasis';
        }
        async function key(button, more, replace) {
            if (!form.elements.hostname.value.trim()) return tell(false, readKey.dataset.first);
            const body = new FormData();
            for (const name of ['csrfmiddlewaretoken', 'hostname']) body.append(name, form.elements[name].value);
            if (more) body.append('trust', more);
            if (replace) body.append('replace', '1');
            button.disabled = true;
            tell(true, '…');
            let told = {ok: false, text: readKey.dataset.lost};
            try {
                const response = await fetch(readKey.dataset.url, {method: 'POST', body});
                if (response.ok) told = await response.json();
            } catch { /* told as not answering */ }
            button.disabled = false;
            tell(told.ok, told.text);
            approved = told.trust || told.replace || '';
            trustKey.hidden = !told.trust;
            replaceKey.hidden = !told.replace;
            part('key-was').hidden = !told.old?.length;
            part('key-old').textContent = (told.old || []).join(', ');
            if (told.fingerprint) {
                part('key-mark').textContent = `${told.kind} ${told.fingerprint}`;
                part('key-compare').textContent = told.compare;
                shown.hidden = false;
            }
            const line = part('host-command');
            if (told.command && line) line.textContent = told.command;  // another key may be set for this address
        }
        readKey.addEventListener('click', () => key(readKey, ''));
        trustKey.addEventListener('click', () => key(trustKey, approved));
        replaceKey.addEventListener('click', () => key(replaceKey, approved, true));
        form.elements.hostname.addEventListener('input', () => {  // what was shown is of another host
            approved = '';
            shown.hidden = trustKey.hidden = replaceKey.hidden = true;
            said.textContent = '';
        });
    }
    form.querySelector('[data-copy]')?.addEventListener('click', async event => {
        const button = event.currentTarget, line = document.getElementById(button.dataset.copy), before = button.textContent;
        try {
            await navigator.clipboard.writeText(line.textContent);
            button.textContent = button.dataset.copied;
            setTimeout(() => { button.textContent = before; }, 2000);
        } catch {  // no secure context: marked, to copy by hand
            getSelection().selectAllChildren(line);
        }
    });

    if (document.body.hasAttribute('data-panel')) document.getElementById('host-cancel').addEventListener('click', event => {
        event.preventDefault();
        window.frameElement?.dispatchEvent(new CustomEvent('panel-close'));
    });
})();
