// Which VMs a schedule is for (templates/vm_choice.html): only the field of the way that is chosen shows, and below it which VMs that is now, and which have such a schedule already. Without this script all fields do.
document.querySelectorAll("[data-vm-choice]").forEach(box => {
    const form = box.closest("form"), told = form.querySelector("[data-chosen-now]"), twice = form.querySelector("[data-chosen-twice]");
    let asked = "";
    async function draw() {
        const chosen = box.querySelector("input:checked")?.value, query = new URLSearchParams({scope: chosen, kind: box.dataset.kind, policy: box.dataset.policy, cluster: box.dataset.cluster});
        for (const day of form.querySelectorAll("[name=weekdays]:checked")) query.append("weekdays", day.value);
        let some = false;
        for (const part of form.querySelectorAll("[data-choice]")) {
            part.hidden = part.dataset.choice !== chosen;
            if (part.hidden) continue;
            for (const option of part.querySelector("select").selectedOptions) if (option.value) {
                query.append(part.querySelector("select").name, option.value);
                some = true;
            }
        }
        if (query.toString() === asked) return;
        asked = query.toString();
        const mine = asked;
        let text = "", lines = [];
        if (some) {
            try {
                const answer = await fetch(box.dataset.preview + "?" + query, {headers: {"X-Requested-With": "XMLHttpRequest"}});
                if (answer.ok) ({text, twice: lines} = await answer.json());
            } catch { /* it is only a hint */ }
        }
        if (mine !== asked) return;  // something else was chosen meanwhile
        told.textContent = text;
        told.hidden = !text;
        twice.hidden = !lines.length;
        twice.querySelector("ul").replaceChildren(...lines.map(line => Object.assign(document.createElement("li"), {textContent: line})));
    }
    form.addEventListener("change", draw);
    draw();
});
