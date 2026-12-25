// A new cluster's steps (vm_wizard.js moves between them): the tag that only redundancy has, and the equal that each host needs for high availability
// (computes.focus.equal; the server checks it again).
(() => {
    const form = document.getElementById('cluster-wizard');
    const tags = document.getElementById('cluster-tags'), tag = document.getElementById('cluster-tag');
    const hint = document.getElementById('hosts-equal'), told = document.getElementById('hosts-alone');
    const hosts = [...form.querySelectorAll('[name=hosts]')];
    const name = box => box.labels[0].textContent.trim();
    function equal(one, other) {
        const [a, b] = [Number(one.dataset.memory), Number(other.dataset.memory)];
        return one.dataset.cpus === other.dataset.cpus && Math.abs(a - b) <= Math.max(a, b) * 0.02;
    }
    function look() {
        const goal = form.elements.goal.value, high = goal === 'all';
        tags.hidden = tag.disabled = goal !== 'vital';
        tag.required = goal === 'vital';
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
    form.addEventListener('change', look);
    look();
})();
