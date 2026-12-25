// The network map: four columns of nodes and the lines between them. Pointing at a node, or reaching it by the keyboard, shows its paths.
(() => {
    const box = document.getElementById('network-map');
    if (!box) return;
    const {nodes, links} = JSON.parse(document.getElementById('network-map-data').textContent);
    const titles = box.dataset.columns.split('|'), xml = 'http://www.w3.org/2000/svg';
    const make = (name, values = {}, text) => {
        const made = document.createElementNS(xml, name);
        for (const [key, value] of Object.entries(values)) made.setAttribute(key, value);
        if (text !== undefined) made.textContent = text;
        return made;
    };
    const by = new Map(nodes.map(node => [node.id, {...node, left: [], right: []}]));
    for (const [from, to] of links) { by.get(from).right.push(to); by.get(to).left.push(from); }
    const columns = [0, 1, 2, 3].filter(column => nodes.some(node => node.column === column)).map(column => [...by.values()].filter(node => node.column === column));
    const STEP = 40, HEIGHT = 30, TOP = 34;
    // each column in the order of what it is joined to on its left, so that few lines cross
    columns.forEach((column, index) => {
        if (index) {
            const mean = node => node.left.length ? node.left.reduce((sum, id) => sum + (by.get(id).row ?? 0), 0) / node.left.length : 1e9;
            const at = new Map(column.map(node => [node, mean(node)]));
            column.sort((a, b) => at.get(a) - at.get(b) || a.name.localeCompare(b.name));
        }
        column.forEach((node, row) => { node.row = row; });
    });
    const tall = Math.max(...columns.map(column => column.length)) * STEP;
    function near(id) {  // everything on the paths through the node, to the left and to the right
        const found = new Set([id]);
        for (const side of ['left', 'right']) {
            const look = [id], seen = new Set([id]);
            while (look.length) for (const next of by.get(look.pop())[side]) if (!seen.has(next)) { seen.add(next); found.add(next); look.push(next); }
        }
        return found;
    }
    function draw() {
        const wide = Math.max(box.clientWidth, columns.length * 190), gap = 70, width = (wide - gap * (columns.length - 1)) / columns.length;
        const svg = make('svg', {width: wide, height: tall + TOP, role: 'group'});
        columns.forEach((column, index) => {
            const x = index * (width + gap), start = TOP + (tall - column.length * STEP) / 2;
            svg.append(make('text', {x, y: 16, class: 'map-title'}, titles[column[0].column]));
            for (const node of column) Object.assign(node, {x, y: start + node.row * STEP + (STEP - HEIGHT) / 2});
        });
        const lines = make('g'), shapes = make('g');
        for (const [from, to] of links) {
            const a = by.get(from), b = by.get(to), x1 = a.x + width, y1 = a.y + HEIGHT / 2, y2 = b.y + HEIGHT / 2, bend = Math.min(60, (b.x - x1) / 2);
            const line = make('path', {d: `M${x1} ${y1}C${x1 + bend} ${y1} ${b.x - bend} ${y2} ${b.x} ${y2}`, class: 'map-line'});
            line.ends = [from, to];
            lines.append(line);
        }
        for (const node of by.values()) {
            const group = make(node.url ? 'a' : 'g', {class: 'map-node' + (node.off ? ' map-off' : ''), transform: `translate(${node.x} ${node.y})`, tabindex: 0});
            if (node.url) group.setAttribute('href', node.url);
            group.node = node.id;
            group.append(make('title', {}, node.name + (node.note ? ' · ' + node.note : '')), make('rect', {width, height: HEIGHT, rx: 6}));
            const label = make('text', {x: 9, y: HEIGHT / 2 + 4.5});
            label.append(make('tspan', {}, node.name));
            if (node.note) label.append(make('tspan', {class: 'map-note', dx: 7}, node.note));
            group.append(label);
            shapes.append(group);
        }
        svg.append(lines, shapes);
        box.replaceChildren(svg);
        for (const text of shapes.querySelectorAll('text')) {  // what does not fit loses its note, then its end
            if (text.getComputedTextLength() <= width - 16) continue;
            text.querySelector('.map-note')?.remove();
            const name = text.firstChild, whole = name.textContent;
            for (let length = whole.length; length > 3 && text.getComputedTextLength() > width - 16; length--) name.textContent = whole.slice(0, length) + '…';
        }
        const show = id => {
            const found = id && near(id);
            svg.classList.toggle('map-chosen', Boolean(found));
            for (const line of lines.children) line.classList.toggle('map-on', Boolean(found) && line.ends.every(end => found.has(end)));
            for (const group of shapes.children) group.classList.toggle('map-on', Boolean(found) && found.has(group.node));
        };
        for (const [on, off] of [['pointerover', 'pointerleave'], ['focusin', 'focusout']]) {
            svg.addEventListener(on, event => show(event.target.closest('.map-node')?.node));
            svg.addEventListener(off, () => show(null));
        }
    }
    draw();
    let waiting;
    new ResizeObserver(() => { clearTimeout(waiting); waiting = setTimeout(draw, 120); }).observe(box);
})();
