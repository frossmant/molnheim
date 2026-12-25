// Shows what the panel pushes, also while no page of it is open, and opens the page it tells of.
self.addEventListener('push', event => {
    let told = {};
    try { told = event.data.json(); } catch { /* shown as it is */ }
    event.waitUntil(self.registration.showNotification(told.title || 'Molnheim', {body: told.body || '', tag: told.tag, renotify: Boolean(told.tag), data: told.path || '/', icon: '/static/icons/app-192.png'}));
});
self.addEventListener('notificationclick', event => {
    event.notification.close();
    const target = new URL(event.notification.data || '/', self.location.origin);
    if (target.origin !== self.location.origin) return;
    event.waitUntil(clients.matchAll({type: 'window'}).then(async windows => {
        const open = windows.find(window => window.frameType === 'top-level');
        if (!open) return clients.openWindow(target.href);
        await open.focus();
        return open.navigate(target.href);
    }));
});
