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
        const list = form.querySelector("[data-sections]");
        const checks = form.querySelector("[data-checks]");
        list.replaceChildren();
        const valid = !form.querySelector("input:invalid, select:invalid, textarea:invalid");
        const submit = finish.querySelector("[type=submit]") || finish.querySelector("button");
        if (submit) submit.disabled = !valid;
        checks.className = "alert py-2 " + (valid ? "alert-success" : "alert-warning");
        checks.textContent = valid ? checks.dataset.ready : checks.dataset.error;
        function element(parent, tag, classes, text) {
            const node = document.createElement(tag);
            node.className = classes;
            if (text) node.textContent = text;
            parent.append(node);
            return node;
        }
        steps.slice(0, -1).forEach((step, index) => {
            const column = element(list, "div", "col-12 col-xl-6");
            const invalid = step.querySelector("input:invalid, select:invalid, textarea:invalid");
            const card = element(column, "section", "border rounded p-3 h-100" + (invalid ? " border-warning" : ""));
            const header = element(card, "div", "d-flex align-items-center justify-content-between mb-2");
            element(header, "h3", "h6 mb-0", step.dataset.step);
            const edit = element(header, "button", "btn btn-sm btn-link p-0", list.dataset.edit);
            edit.type = "button";
            edit.setAttribute("aria-label", list.dataset.edit + " " + step.dataset.step);
            edit.onclick = () => { show(index); invalid?.reportValidity(); };
            const details = element(card, "dl", "row gy-1 mb-0 small");
            for (const field of step.querySelectorAll("input,select,textarea")) {
                if (field.closest("#primary-cache[hidden]") || field.matches(":disabled, [data-unit], [type=hidden], [type=password], [type=radio]:not(:checked), [type=checkbox]:not(:checked), .ts-control input") ||
                    !field.value || field.id === "storage-control") continue;
                let label = field.getAttribute("aria-label") || field.labels?.[0]?.textContent.trim() || field.name;
                let value = field.options ? [...field.selectedOptions].map(o => o.text.trim()).filter(Boolean).join(", ") : field.value;
                if (field.type === "checkbox") value = field.dataset.told || list.dataset.enabled;
                if (field.type === "radio") {
                    label = field.closest("fieldset")?.querySelector("legend")?.textContent || step.dataset.step;
                    value = field.labels[0]?.querySelector(".fw-semibold")?.textContent || field.value;
                }
                if (field.nextElementSibling?.matches("[data-unit]")) value += " " + field.nextElementSibling.selectedOptions[0].text;
                if (!label || !value) continue;
                element(details, "dt", "col-sm-5 text-body-secondary fw-normal", label);
                element(details, "dd", "col-sm-7 mb-0 fw-semibold", value);
            }
            if (!details.children.length) element(card, "span", "small text-body-secondary", list.dataset.empty);
        });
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
        rail.scrollLeft = buttons[index].offsetLeft - rail.offsetLeft - rail.clientWidth / 3;  // where the steps do not fit (a phone)
        if (focus) {
            buttons[index].focus({preventScroll: true});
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
    const profile = form.querySelector("#guest-profile");
    const help = form.querySelector("#profile-help");
    profile.onchange = () => { help.textContent = profile.value.startsWith("windows") ? help.dataset.windows : help.dataset.linux; };
    profile.onchange();
    const scale = {MB: 1, GB: 1024, TB: 1048576};
    function bindSize(input, unit) {
        let previous = unit.value;
        function validate() {
            const mb = input.valueAsNumber * scale[unit.value];
            input.setCustomValidity(!input.value || (Number.isInteger(mb) && mb >= 1 && mb <= 99999999 * 1024)
                ? "" : form.querySelector("#extra-disks").dataset.sizeError);
        }
        unit.onchange = () => {
            if (input.value) input.value = input.valueAsNumber * scale[previous] / scale[unit.value];
            previous = unit.value;
            validate();
        };
        input.addEventListener("input", () => { previous = unit.value; validate(); });
        validate();
    }
    for (const unit of form.querySelectorAll("[data-unit]")) bindSize(unit.previousElementSibling, unit);
    const ram = form.querySelector("#vm_memory");
    const maxRam = form.querySelector("#vm_max_memory");
    const ramUnit = ram.nextElementSibling;
    const maxUnit = maxRam.nextElementSibling;
    let linked = !maxRam.value || (ram.value === maxRam.value && ramUnit.value === maxUnit.value);
    function checkRam() {
        if (maxRam.validationMessage === maxRam.dataset.limitError) maxRam.setCustomValidity("");
        if (ram.valueAsNumber * scale[ramUnit.value] > maxRam.valueAsNumber * scale[maxUnit.value]) {
            maxRam.setCustomValidity(maxRam.dataset.limitError);
        }
    }
    function syncRam() {
        if (linked) {
            maxUnit.value = ramUnit.value;
            maxRam.value = ram.value;
            maxRam.dispatchEvent(new Event("input"));
        }
        checkRam();
    }
    ram.addEventListener("input", syncRam);
    ramUnit.addEventListener("change", syncRam);
    maxRam.addEventListener("input", event => {
        if (event.isTrusted) linked = false;
        checkRam();
    });
    maxUnit.addEventListener("change", () => { linked = false; checkRam(); });
    form.addEventListener("click", event => {
        if (event.target.closest(".preset")) linked = true;
    }, true);
    syncRam();
    const restoredUnits = JSON.parse(document.getElementById("extra-unit-values").textContent);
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
        const unit = form.querySelector("[name=disk_unit]").cloneNode(true);
        unit.name = "extra_unit";
        unit.value = restoredUnits[index] || "GB";
        input.step = "any";
        input.min = "0";
        bindSize(input, unit);
        row.append(label, input, unit, remove);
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

    const iso = form.querySelector("#iso");
    const bus = form.querySelector("#vm_add_cdrom");
    const status = form.querySelector("#media-status");
    const pool = iso.dataset.pool;
    function mediaState() {
        iso.disabled = iso.length < 2;
    }
    // an image needs a drive, and without a drive there is no image
    iso.onchange = () => { if (iso.value && bus.value === "None") bus.value = [...bus.options].find(option => option.value !== "None")?.value || "None"; };
    bus.onchange = () => { if (bus.value === "None") iso.value = ""; };
    if (pool) {
        $.getJSON(volumes_url(pool), data => {
            for (const file of data.vols.filter(v => /\.iso$/i.test(v) && !v.includes("/"))) {
                const value = pool + "/" + file;
                iso.add(new Option(file, value, false, value === iso.dataset.initial));
            }
            status.textContent = iso.length > 1 ? "" : status.dataset.empty;
            mediaState();
        }).fail(() => { status.textContent = status.dataset.failed; });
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
