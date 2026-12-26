// Which VMs a schedule is for (templates/vm_choice.html): only the field of the way that is chosen shows, and below it which VMs that is now. Without this script all fields do.
document.querySelectorAll("[data-vm-choice]").forEach(box => {
    const form = box.closest("form"), told = form.querySelector("[data-chosen-now]");
    let asked = "";
    async function draw() {
        const chosen = box.querySelector("input:checked")?.value, query = new URLSearchParams({scope: chosen});
        for (const part of form.querySelectorAll("[data-choice]")) {
            part.hidden = part.dataset.choice !== chosen;
            if (part.hidden || chosen === "instances") continue;
            for (const option of part.querySelector("select").selectedOptions) if (option.value) query.append(part.querySelector("select").name, option.value);
        }
        if (query.toString() === asked) return;
        asked = query.toString();
        const mine = asked;
        let text = "";
        if (query.size > 1) {
            try {
                const answer = await fetch(box.dataset.preview + "?" + query, {headers: {"X-Requested-With": "XMLHttpRequest"}});
                if (answer.ok) text = (await answer.json()).text;
            } catch { /* it is only a hint */ }
        }
        if (mine !== asked) return;  // something else was chosen meanwhile
        told.textContent = text;
        told.hidden = !text;
    }
    form.addEventListener("change", draw);
    draw();
});
