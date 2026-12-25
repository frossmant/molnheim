// A new cluster's steps (vm_wizard.js moves between them): the equal that each host needs for high availability
// (computes.focus.equal; the server checks it again).
(() => {
    const form = document.getElementById('cluster-wizard');
    const hint = document.getElementById('hosts-equal'), told = document.getElementById('hosts-alone');
    const hosts = [...form.querySelectorAll('[name=hosts]')];
    const name = box => box.labels[0].textContent.trim();
    function equal(one, other) {
        const [a, b] = [Number(one.dataset.memory), Number(other.dataset.memory)];
        return one.dataset.cpus === other.dataset.cpus && Math.abs(a - b) <= Math.max(a, b) * 0.02;
    }
    function look() {
        const high = form.elements.goal.value === 'all';
        hint.hidden = !high;
        const chosen = hosts.filter(box => box.checked), known = chosen.filter(box => box.dataset.memory);
        const unknown = high ? chosen.filter(box => !box.dataset.memory) : [];
        const alone = high ? known.filter(box => !known.some(other => other !== box && equal(box, other))) : [];
        const text = [[told.dataset.text, alone], [told.dataset.unknown, unknown]].filter(([, boxes]) => boxes.length)
            .map(([words, boxes]) => words.replace('%(hosts)s', boxes.map(name).join(', '))).join(' · ');
        told.hidden = !text;
        told.textContent = text;
        for (const box of hosts) box.setCustomValidity('');
        (alone[0] || unknown[0])?.setCustomValidity(text);
    }
    // a side is chosen for each host only in a redundancy group
    const kind = form.elements.redundancy;
    function sides() {
        for (const cell of form.querySelectorAll('[data-side-of]')) cell.hidden = !kind.value;
    }
    kind.addEventListener('change', sides);
    sides();
    form.addEventListener('change', look);
    look();
})();
