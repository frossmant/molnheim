(() => {
    const key = 'molnheim.density.' + document.currentScript.dataset.user;
    const root = document.documentElement;
    try {
        if (!root.dataset.density && localStorage.getItem(key) === 'compact') root.dataset.density = 'compact';
    } catch {}
    document.addEventListener('DOMContentLoaded', () => {
        const control = document.getElementById('display-density');
        if (!control) return;
        control.value = root.dataset.density || 'comfortable';
        control.onchange = () => {
            root.dataset.density = control.value;
            // autosave.js keeps it with the account
        };
    });
})();
