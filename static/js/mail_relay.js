// The mail server's form: the usual port of each kind of encryption, and a test of what is written, before it is saved.
(() => {
    const form = document.getElementById('mail-form'), field = name => form.elements[name];
    const PORTS = {none: '25', starttls: '587', tls: '465'};
    const plain = document.getElementById('mail-plain'), answer = document.getElementById('mail-answer'), button = document.getElementById('mail-test');
    let before = field('security').value;
    function shown() {
        const none = field('security').value === 'none';
        field('verify').closest('.form-check').parentElement.hidden = none;
        plain.hidden = !none || !field('user').value;
    }
    field('security').addEventListener('change', () => {
        if (!field('port').value || field('port').value === PORTS[before]) field('port').value = PORTS[field('security').value];
        before = field('security').value;
        shown();
    });
    field('user').addEventListener('input', shown);
    shown();
    button.addEventListener('click', async () => {
        const body = new FormData(form);
        body.append('to', document.getElementById('mail-to').value);
        button.disabled = true;
        answer.textContent = '…';
        answer.className = 'small mt-2 mb-0';
        let told = {ok: false, text: button.dataset.lost};
        try {
            const response = await fetch(button.dataset.url, {method: 'POST', body});
            if (response.ok) told = await response.json();
        } catch { /* told as not answering */ }
        answer.textContent = told.text;
        answer.classList.add(told.ok ? 'text-success-emphasis' : 'text-danger-emphasis');
        button.disabled = false;
    });
})();
