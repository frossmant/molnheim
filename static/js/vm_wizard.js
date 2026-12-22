// Keep a single form and submission key while moving between steps.
(() => {
    const form = document.querySelector("[data-review]")?.closest("form");
    if (!form) return;
    const steps = [...form.querySelectorAll(":scope > [data-step]")];
    const nav = form.querySelector("[data-navigation]");
    const next = nav.querySelector("[data-next]");
    const prev = nav.querySelector("[data-prev]");
    const finish = form.querySelector("[data-finish]");
    const rail = document.getElementById("creation-steps") || document.createElement("ol");
    const offset = rail.children.length;
    rail.className = "list-unstyled d-flex gap-2 flex-wrap small";
    if (!offset) steps[0].before(rail);
    let current = 0;
    const buttons = steps.map((step, index) => {
        const item = document.createElement("li");
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = (index + offset + 1) + ". " + step.dataset.step;
        button.onclick = () => show(index);
        item.append(button);
        rail.append(item);
        return button;
    });

    function review() {
        const list = form.querySelector("[data-review] dl");
        list.replaceChildren();
        for (const step of steps.slice(0, -1)) {
            const values = [];
            for (const field of step.querySelectorAll("input,select,textarea")) {
                if (field.closest("#primary-cache[hidden]") || field.matches(":disabled, [type=hidden], [type=radio]:not(:checked), [type=checkbox]:not(:checked), .ts-control input") ||
                    !field.value || field.id === "storage-control") continue;
                const label = field.getAttribute("aria-label") || field.labels?.[0]?.textContent.trim() || field.name;
                if (field.type === "checkbox") values.push(label);
                else if (field.type === "radio") values.push(field.labels[0]?.querySelector(".fw-semibold")?.textContent || field.value);
                else {
                    const value = field.options ? [...field.selectedOptions].map(o => o.text.trim()).filter(Boolean).join(", ") : field.value;
                    if (!value) continue;
                    values.push(label ? label + ": " + value : value);
                }
            }
            const key = document.createElement("dt");
            key.className = "col-sm-3 mb-2";
            key.textContent = step.dataset.step;
            const value = document.createElement("dd");
            value.className = "col-sm-9 mb-3";
            value.textContent = values.join(" · ") || "—";
            list.append(key, value);
        }
    }

    function show(index, focus = true) {
        current = index;
        steps.forEach((step, i) => {
            step.hidden = i !== index;
            buttons[i].disabled = i > index;
            buttons[i].className = "btn btn-sm " + (i === index ? "btn-primary" : "btn-outline-secondary");
            if (i === index) buttons[i].setAttribute("aria-current", "step");
            else buttons[i].removeAttribute("aria-current");
        });
        prev.disabled = index === 0;
        next.hidden = index === steps.length - 1;
        finish.hidden = !next.hidden;
        if (next.hidden) review();
        if (focus) {
            buttons[index].focus();
            rail.scrollIntoView({block: "nearest"});
        }
    }

    function advance() {
        const step = steps[current];
        const invalid = step.querySelector("input:invalid, select:invalid, textarea:invalid");
        if (invalid) {
            invalid.reportValidity();
            return;
        }
        for (const id of ["image-control", "network-control"]) {
            const picker = step.querySelector("#" + id);
            if (picker && !picker.matches(":disabled") && !picker.value) {
                picker.tomselect.focus();
                picker.tomselect.open();
                return;
            }
        }
        show(current + 1);
    }
    prev.onclick = () => show(current - 1);
    next.onclick = advance;
    form.addEventListener("submit", event => {
        if (!next.hidden) {
            event.preventDefault();
            event.stopImmediatePropagation();
            advance();
        }
    }, true);
    nav.hidden = false;
    show(Math.max(0, steps.findIndex(step => step.querySelector(".is-invalid"))), false);

    if (form.id !== "create-vm-form") return;
    const primaryCache = form.querySelector("#primary-cache");
    const existing = form.querySelector("#source-existing");
    const newDisk = form.querySelector("#source-new");
    const fromTemplate = form.querySelector("#source-template");
    function cacheVisibility() {
        primaryCache.hidden = !existing.disabled;
        if (!newDisk.disabled) form.querySelector("#extra-disks").before(primaryCache);
        else if (!fromTemplate.disabled) fromTemplate.append(primaryCache);
        else existing.after(primaryCache);
    }
    const cacheObserver = new MutationObserver(cacheVisibility);
    for (const source of [newDisk, existing, fromTemplate]) {
        cacheObserver.observe(source, {attributes:true, attributeFilter:["disabled"]});
    }
    cacheVisibility();
    const disks = form.querySelector("#extra-disks");
    const add = form.querySelector("#add-disk");
    const restoredCache = JSON.parse(document.getElementById("extra-cache-values").textContent);
    function addDisk(size, index) {
        const row = document.createElement("div");
        row.className = "input-group mt-3";
        const label = document.createElement("span");
        label.className = "input-group-text";
        label.textContent = disks.dataset.size;
        const input = document.createElement("input");
        Object.assign(input, {name: "extra_disk", type: "number", min: 1, value: size, required: true, className: "form-control"});
        input.setAttribute("aria-label", disks.dataset.size);
        const remove = document.createElement("button");
        Object.assign(remove, {type: "button", className: "btn btn-outline-danger", textContent: disks.dataset.remove});
        remove.onclick = () => { row.remove(); add.disabled = false; };
        row.append(label, input, remove);
        const source = form.querySelector("#vm_cache_mode");
        const advanced = document.createElement("details");
        advanced.className = "w-100 mt-2";
        advanced.append(source.closest("details").querySelector("summary").cloneNode(true));
        const cache = source.cloneNode(true);
        cache.removeAttribute("id");
        cache.name = "extra_cache";
        cache.value = restoredCache[index] ?? source.value;
        const caption = document.createElement("label");
        caption.textContent = source.labels[0].textContent;
        cache.setAttribute("aria-label", caption.textContent);
        caption.append(cache);
        advanced.append(caption);
        row.append(advanced);
        disks.append(row);
        add.disabled = disks.children.length >= 15;
        if (!size) input.focus();
    }
    add.onclick = () => addDisk("");
    JSON.parse(document.getElementById("extra-disk-values").textContent).forEach(addDisk);

    const pool = form.querySelector("#iso-pool");
    const iso = form.querySelector("#iso");
    const bus = form.querySelector("#vm_add_cdrom");
    function mediaState() {
        const off = bus.value === "None";
        pool.disabled = off;
        iso.disabled = off || !pool.value || iso.length < 2;
    }
    bus.onchange = mediaState;
    mediaState();
    function loadMedia(initial) {
        const name = pool.value;
        iso.length = 1;
        mediaState();
        if (iso.request) iso.request.abort();
        if (name) load_list(iso, volumes_url(name), data => {
            for (const file of data.vols.filter(v => /\.iso$/i.test(v))) {
                const value = name + "/" + file;
                iso.add(new Option(file, value, false, value === initial));
            }
            mediaState();
        });
    }
    pool.onchange = () => loadMedia("");
    if (iso.dataset.initial) {
        pool.value = iso.dataset.initial.split("/")[0];
        loadMedia(iso.dataset.initial);
    }
    const selected = JSON.parse(document.getElementById("selected-devices").textContent);
    const load = form.querySelector("#list-devices");
    const list = form.querySelector("#device-list");
    load.onclick = async () => {
        load.disabled = true;
        try {
            const response = await fetch("?host_devices=1");
            const {devices} = await response.json();
            list.textContent = devices.length ? "" : list.dataset.empty;
            for (const device of devices) {
                const label = document.createElement("label");
                label.className = "d-block py-1";
                const box = document.createElement("input");
                Object.assign(box, {type: "checkbox", name: "host_devices", className: "form-check-input me-2",
                    value: device.id, checked: selected.includes(device.id)});
                label.append(box, device.label);
                list.append(label);
            }
            load.hidden = true;
        } catch {
            list.textContent = list.dataset.error;
            load.disabled = false;
        }
    };
    if (selected.length) load.click();
})();
