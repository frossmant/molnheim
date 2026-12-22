// Target pools must come from the currently selected host. The server
// rechecks the pool on save, including its type and active state.
document.querySelectorAll("select[data-pools]").forEach(select => {
    const compute = select.form.elements.compute;
    const prompt = select.options[0].text;
    let initial = select.dataset.initial;
    let generation = 0;
    function offer() {
        const version = ++generation;
        const host = compute.value;
        const previous = initial;
        initial = "";
        select.replaceChildren(new Option(host ? select.dataset.loading : prompt, ""));
        select.disabled = true;
        if (!host) return;
        $.getJSON(select.dataset.pools.replace("/0/", "/" + encodeURIComponent(host) + "/"))
            .done(pools => {
                if (version !== generation || compute.value !== host) return;
                select.options[0].text = pools.length ? prompt : select.dataset.empty;
                for (const pool of pools) select.add(new Option(pool.name, pool.name, false, pool.name === previous));
                select.disabled = !pools.length;
            }).fail(() => {
                if (version === generation) select.options[0].text = select.dataset.error;
            });
    }
    compute.addEventListener("change", offer);
    select.form.addEventListener("submit", event => {
        if (select.disabled || !select.value) event.preventDefault();
    });
    offer();
});

// A form's storage pool field (data-pools: compute 0's pool list, vmbackups.views.pools) offers
// the pools of the compute chosen in the same form. A name can still be typed: the server checks it
// as before. An answer for a compute no longer chosen is left out.
document.querySelectorAll("input[data-pools]").forEach(function (input) {
    var compute = input.form.elements.compute;
    if (!compute) return;
    var list = document.createElement("datalist");
    list.id = input.id + "-choices";
    input.after(list);
    input.setAttribute("list", list.id);
    input.setAttribute("autocomplete", "off");
    function offer() {
        var asked = compute.value;
        list.replaceChildren();
        if (!asked) return;
        $.getJSON(input.dataset.pools.replace("/0/", "/" + encodeURIComponent(asked) + "/")).done(function (pools) {
            if (compute.value !== asked) return;
            list.replaceChildren.apply(list, pools.map(function (pool) { return new Option(pool.name); }));
        });
    }
    compute.addEventListener("change", offer);
    offer();
});
