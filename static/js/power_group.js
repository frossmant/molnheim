// The form of a power saving group: its quiet time drawn on the day, and the list of VMs where they are chosen one by one.
(() => {
    const form = document.getElementById('power-group-form');
    const hours = form.querySelector('.pg-hours'), minutes = text => { const [h, m] = text.split(':').map(Number); return h * 60 + m; };
    function draw() {
        const off = form.elements.action.value === 'off', every = form.querySelector('[data-everyone]');
        every.hidden = off;  // all VMs of a cluster are not shut down at once
        for (const part of form.querySelectorAll('[data-chosen]')) part.hidden = !off && form.elements.vms.value === 'all';
        const from = minutes(form.elements.starts.value), to = minutes(form.elements.ends.value);
        if (Number.isNaN(from + to)) return;
        hours.replaceChildren(...(from < to ? [[from, to]] : [[0, to], [from, 1440]]).filter(([a, b]) => b > a).map(([a, b]) => {
            const part = document.createElement('i');
            part.style.left = a / 14.4 + '%';
            part.style.width = (b - a) / 14.4 + '%';
            return part;
        }));
    }
    form.addEventListener('input', draw);
    form.addEventListener('change', draw);
    draw();
})();
