// A VM that is made (templates/setup_choice.html): how it is backed up follows from its VM group and tags, so it is asked again when these change.
(() => {
    const box = document.querySelector("[data-backups]"), form = box?.closest("form");
    if (!form) return;
    const group = form.querySelector("[name=vm_group]"), tags = form.querySelector("[name=vm-tags]");
    let last = 0;
    async function ask() {
        const mine = ++last, query = new URLSearchParams({vm_group: group ? group.value : box.dataset.group, chosen: box.querySelector("select")?.value || ""});
        for (const option of tags.selectedOptions) query.append("tags", option.value);
        try {
            const answer = await fetch(box.dataset.url + "?" + query, {headers: {"X-Requested-With": "XMLHttpRequest"}});
            if (!answer.ok || mine !== last) return;
            const page = new DOMParser().parseFromString(await answer.text(), "text/html");
            if (mine === last) box.replaceChildren(...page.body.childNodes);
        } catch { /* what is shown stays */ }
    }
    for (const field of [group, tags]) field?.addEventListener("change", ask);
})();
