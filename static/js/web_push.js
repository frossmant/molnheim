// The profile's button that turns on notifications in this browser.
(() => {
    const box = document.getElementById('web-push'), button = document.getElementById('push-on'), note = document.getElementById('push-note');
    if (!box) return;
    const tell = text => { note.textContent = text; };
    const bytes = text => Uint8Array.from(atob(text.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0));
    const apple = /iPhone|iPad/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
    if (!window.isSecureContext) { button.disabled = true; return tell(box.dataset.insecure); }
    if (!('serviceWorker' in navigator) || !('PushManager' in window)) { button.disabled = true; return tell(apple ? box.dataset.apple : box.dataset.none); }
    if (Notification.permission === 'denied') { button.disabled = true; return tell(box.dataset.denied); }
    navigator.serviceWorker.getRegistration('/').then(async found => {
        const mine = await found?.pushManager.getSubscription();
        const row = mine && [...document.querySelectorAll('[data-endpoint]')].find(row => row.dataset.endpoint === mine.endpoint);
        if (row) { row.querySelector('[data-this]').hidden = false; button.hidden = true; }
    }).catch(() => {});
    button.addEventListener('click', async () => {
        button.disabled = true;
        try {
            if (await Notification.requestPermission() !== 'granted') return tell(box.dataset.denied);
            await navigator.serviceWorker.register('/sw.js');
            const worker = await navigator.serviceWorker.ready;
            const old = await worker.pushManager.getSubscription();
            if (old) await old.unsubscribe();  // one made with an earlier key of the panel
            const mine = await worker.pushManager.subscribe({userVisibleOnly: true, applicationServerKey: bytes(box.dataset.key)});
            const answer = await fetch(box.dataset.url, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRFToken': document.querySelector('[name=csrfmiddlewaretoken]').value}, body: JSON.stringify(mine)});
            if (answer.ok) return location.reload();
            await mine.unsubscribe();
            tell((await answer.json().catch(() => ({}))).error || box.dataset.failed);
        } catch (error) {
            tell(box.dataset.failed + ' ' + (error.message || ''));
        } finally {
            button.disabled = false;
        }
    });
})();
