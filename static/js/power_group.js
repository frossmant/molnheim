// The form of a power saving group: its quiet time drawn on the hours of a day.
(() => {
    const form = document.getElementById('power-group-form');
    const hours = form.querySelector('.pg-hours'), minutes = text => { const [h, m] = text.split(':').map(Number); return h * 60 + m; };
    function draw() {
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
