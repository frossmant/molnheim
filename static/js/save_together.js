// The parts of a VM's options are forms of their own, each with its rights and its line in the log. One Save sends those that
// were changed, one after another, and reads the page again: what each of them says is shown then. Without this script each has its button.
(() => {
    const root = document.querySelector("[data-save-together]"), bar = root?.querySelector("[data-save-bar]");
    if (!bar) return;
    const button = bar.querySelector("button"), told = bar.querySelector("[role=status]");
    const read = form => JSON.stringify([...new FormData(form)]);
    const parts = [...root.querySelectorAll("form[data-part]")].map(form => {
        const own = form.querySelector("button:not([type=button])");
        own.hidden = true;
        // as the server sent it: something may have been typed before this script ran, and is a change then
        const sent = form.cloneNode(true);
        sent.reset();
        return {form, own, was: read(sent)};
    });
    // what makes the VM a template is last: a template refuses some of the others
    parts.sort((a, b) => a.form.hasAttribute("data-last") - b.form.hasAttribute("data-last"));
    const changed = () => parts.filter(part => read(part.form) !== part.was);
    function look() {
        const some = changed().length > 0;
        button.disabled = !some;
        told.textContent = some ? told.dataset.changed : "";
        // Safari shows today's date in an empty field
        for (const none of root.querySelectorAll("[data-no-date]")) none.hidden = Boolean(document.getElementById(none.dataset.noDate).value);
    }
    async function save() {
        const waiting = changed().filter(part => part.form.reportValidity());
        if (!waiting.length || waiting.length !== changed().length) return;
        button.disabled = true;
        told.textContent = told.dataset.saving;
        try {
            for (const part of waiting) {
                const body = new FormData(part.form);
                if (part.own.name) body.append(part.own.name, part.own.value);
                // the answer is a redirect; it is not followed, or the page that nobody sees would take the messages
                const answer = await fetch(part.form.getAttribute("action"), {method: "POST", body, redirect: "manual"});
                if (answer.type !== "opaqueredirect" && !answer.ok) throw new Error(answer.status);
                part.was = read(part.form);
            }
        } catch {
            told.textContent = told.dataset.failed;
            button.disabled = false;
            return;
        }
        window.unsavedForms?.forget();
        location.hash = "options";
        location.reload();
    }
    for (const {form} of parts) form.addEventListener("submit", event => { event.preventDefault(); save(); });
    button.addEventListener("click", save);
    for (const kind of ["input", "change"]) root.addEventListener(kind, look);
    root.addEventListener("reset", () => setTimeout(look));
    bar.hidden = false;
    look();
})();
