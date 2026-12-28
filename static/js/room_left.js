// What a new VM may take on its host, told while its size is chosen (room_left.html): the server's numbers are read once, when the line comes into view.
(() => {
    const units = {MB: 1024, GB: 1048576, TB: 1073741824}, names = ['KiB', 'MiB', 'GiB', 'TiB'];
    const size = kib => {
        let step = 0;
        while (kib >= 1024 && step < names.length - 1) { kib /= 1024; step++; }
        return new Intl.NumberFormat(document.documentElement.lang || undefined, {maximumFractionDigits: 1}).format(Math.floor(kib * 10) / 10) + '\u00a0' + names[step];
    };
    for (const line of document.querySelectorAll('[data-room]')) {
        const form = line.closest('form'), memory = document.getElementById(line.dataset.memory), choice = form.elements.redundant, cpus = document.getElementById(line.dataset.vcpu);
        const unit = memory.nextElementSibling?.matches('[data-unit]') ? memory.nextElementSibling : null;
        const say = (key, values) => line.dataset[key].replace(/%\((\w+)\)s/g, (_, name) => values[name]);
        let found = null;
        function draw() {
            if (!found?.here) return;
            const need = memory.valueAsNumber * (unit ? units[unit.value] : 1024) || 0, chosen = choice?.value, inside = Boolean(chosen) && chosen in found.here.inside;
            const most = row => chosen in row.inside ? row.inside[chosen] : row.no, here = found.here, over = need > most(here);
            const values = {most: size(most(here)), kept: size(here.kept), group: inside && here.group.includes(', ') ? choice.selectedOptions[0].text : here.group};
            let text = here.group ? (most(here) < 1024 ? 'none' : over ? inside ? 'overInside' : 'over' : inside ? 'inside' : 'kept') : over ? 'full' : 'free';
            if (text === 'kept' && here.kept < 1024) text = 'free';
            if (over && most(here) >= here.kept + here.no - 1024) text = 'full';  // all there is, not what the group leaves
            if (text === 'full' && here.strict) text = 'refused';
            text = say(text, values);
            const wanted = cpus?.valueAsNumber || 0, tooMany = here.cpus !== null && wanted > here.cpus;
            if (here.cpus !== null && cpus) text += ' ' + say(tooMany ? 'cpusOver' : 'cpus', {left: here.cpus, limit: here.cpu_limit});
            const group = form.elements.vm_group?.value ?? line.dataset.group;
            const share = found.shares.find(row => (group === row.group || group.startsWith(row.group + ' / ')) && (row.memory !== null && need > row.memory || row.cpus !== null && wanted > row.cpus));
            if (share) text = say('share', {group: share.group, memory: share.memory === null ? '∞' : size(share.memory), cpus: share.cpus ?? '∞'});
            if (over && found.others.length) {
                const fits = found.others.filter(row => need <= most(row)).sort((a, b) => most(b) - most(a)).slice(0, 3);
                text += ' ' + (fits.length ? say('others', {hosts: fits.map(row => row.name).join(', ')}) : line.dataset.nowhere);
            }
            if (line.textContent !== text) line.textContent = text;
            line.classList.toggle('is-over', over || tooMany || Boolean(share));
            line.hidden = false;
        }
        form.addEventListener('input', draw);
        form.addEventListener('change', draw);
        form.addEventListener('click', event => { if (event.target.closest('.preset')) setTimeout(draw); });
        // the line itself is hidden until there is something to say
        const seen = new IntersectionObserver(async entries => {
            if (!entries.some(entry => entry.isIntersecting)) return;
            seen.disconnect();
            try { found = await (await panelFetch(line.dataset.room)).json(); } catch { return; }
            draw();
        });
        seen.observe(memory);
    }
    // a host's own page: the part of its memory that is kept for a redundancy group
    for (const line of document.querySelectorAll('[data-kept-room]')) (async () => {
        let here;
        try { here = (await (await panelFetch(line.dataset.keptRoom)).json()).here; } catch { return; }
        if (!here?.group || here.kept < 1024) return;
        const values = {kept: size(here.kept), group: here.group, free: size(here.no)};
        line.textContent = line.dataset.text.replace(/%\((\w+)\)s/g, (_, name) => values[name]);
        line.hidden = false;
        const bar = line.parentElement.querySelector('.progress-stacked');
        const taken = [...bar.children].reduce((sum, part) => sum + parseFloat(part.style.width), 0);
        const part = document.createElement('div');
        part.className = 'progress is-kept';
        part.setAttribute('role', 'presentation');
        part.style.width = Math.max(0, Math.min(100 - taken, 100 * here.kept / here.size)) + '%';
        part.append(document.createElement('div'));
        part.firstChild.className = 'progress-bar';
        bar.append(part);
    })();
})();
