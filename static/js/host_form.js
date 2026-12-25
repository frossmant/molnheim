// A host's form: the fields of the connection type chosen, and the sites and clusters of the organization chosen.
(() => {
    const form = document.getElementById('host-form');
    const login = form.querySelector('[data-login]');
    function kind() {
        const chosen = form.querySelector('input[name=type]:checked')?.value;
        for (const part of form.querySelectorAll('[data-kinds]')) {
            part.hidden = !part.dataset.kinds.split(' ').includes(chosen);
            if (part.matches('button')) part.disabled = part.hidden;
        }
        login.querySelector('label').textContent = chosen === '2' ? login.dataset.loginSsh : login.dataset.login;
    }
    form.querySelectorAll('input[name=type]').forEach(radio => radio.addEventListener('change', kind));
    kind();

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

    const tryBmc = document.getElementById('try-bmc'), answer = document.getElementById('bmc-answer');
    tryBmc.addEventListener('click', async () => {
        const body = new FormData();
        for (const name of ['csrfmiddlewaretoken', 'bmc_address', 'bmc_login', 'bmc_password']) body.append(name, form.elements[name].value);
        tryBmc.disabled = true;
        answer.textContent = '…';
        answer.className = 'small';
        let told = {ok: false, text: tryBmc.dataset.lost};
        try {
            const response = await fetch(tryBmc.dataset.url, {method: 'POST', body});
            if (response.ok) told = await response.json();
        } catch { /* told as not answering */ }
        answer.textContent = told.text;
        answer.className = `small ${told.ok ? 'text-success-emphasis' : 'text-danger-emphasis'}`;
        tryBmc.disabled = false;
    });

    if (document.body.hasAttribute('data-panel')) document.getElementById('host-cancel').addEventListener('click', event => {
        event.preventDefault();
        window.frameElement?.dispatchEvent(new CustomEvent('panel-close'));
    });
})();
