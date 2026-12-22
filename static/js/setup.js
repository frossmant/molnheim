// All steps share one CSRF-protected POST. Without JS the complete form stays visible.
(() => {
    const form = document.getElementById("setup-form");
    const steps = Array.from(form.querySelectorAll("fieldset"));
    const next = document.getElementById("setup-next");
    const back = document.getElementById("setup-back");
    const finish = form.querySelector('[type="submit"]');
    let current = 0;
    function show(index) {
        current = index;
        steps.forEach((step, i) => { step.hidden = i !== index; });
        back.hidden = index === 0;
        next.hidden = index === steps.length - 1;
        finish.hidden = !next.hidden;
        const title = steps[index].querySelector("legend");
        title.tabIndex = -1;
        title.focus();
    }
    function advance() {
        for (const field of steps[current].elements) {
            if (!field.reportValidity()) return;
        }
        show(current + 1);
    }
    next.addEventListener("click", advance);
    back.addEventListener("click", () => show(current - 1));
    form.noValidate = true;
    form.addEventListener("submit", event => {
        if (current < steps.length - 1) {
            event.preventDefault();
            advance();
        }
    });
    show(Math.max(0, steps.findIndex(step => step.querySelector(".errorlist"))));
})();
