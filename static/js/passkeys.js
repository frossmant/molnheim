// Passkeys (accounts/passkeys.py): adding one on the profile, and signing in with one. The browser's
// WebAuthn calls take bytes, which travel as base64url.
(() => {
    const box = document.querySelector('[data-passkey]');
    if (!box || !window.PublicKeyCredential || !window.isSecureContext || /^[\d.]+$|:/.test(location.hostname)) return;  // no passkeys for a bare address
    const button = box.querySelector('button');
    const note = box.querySelector('[role=status]');
    box.hidden = false;
    const bytes = text => Uint8Array.from(atob(text.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0));
    const text = buffer => btoa(String.fromCharCode(...new Uint8Array(buffer))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
    async function send(url, body) {
        const response = await fetch(url, {method: 'POST', credentials: 'same-origin', body: JSON.stringify(body || {}),
            headers: {'Content-Type': 'application/json', 'X-CSRFToken': box.querySelector('[name=csrfmiddlewaretoken]').value,
                'X-Requested-With': 'XMLHttpRequest'}});
        const answer = await response.json().catch(() => ({}));
        if (!response.ok) throw Error(answer.detail || box.dataset.failed);
        return answer;
    }
    async function run() {
        const options = await send(box.dataset.options);
        options.challenge = bytes(options.challenge);
        for (const key of [...(options.excludeCredentials || []), ...(options.allowCredentials || [])]) key.id = bytes(key.id);
        const adding = Boolean(options.user);
        if (adding) options.user.id = bytes(options.user.id);
        let found;
        try {
            found = await (adding ? navigator.credentials.create({publicKey: options}) : navigator.credentials.get({publicKey: options}));
        } catch (error) {
            if (error.name === 'InvalidStateError') throw Error(box.dataset.known);
            throw Error(box.dataset.stopped);  // closed, or no passkey here
        }
        const response = {clientDataJSON: text(found.response.clientDataJSON)};
        for (const key of ['attestationObject', 'authenticatorData', 'signature', 'userHandle'])
            if (found.response[key]) response[key] = text(found.response[key]);
        return send(box.dataset.done, {
            credential: {id: found.id, rawId: text(found.rawId), type: found.type, response, clientExtensionResults: {}},
            name: box.querySelector('[name=passkey_name]')?.value, next: box.dataset.next});
    }
    button.addEventListener('click', async () => {
        button.disabled = true;
        note.textContent = '';
        try {
            const answer = await run();
            if (answer.next) location.assign(answer.next); else location.reload();
        } catch (error) {
            note.textContent = error.message;
            button.disabled = false;
        }
    });
})();
