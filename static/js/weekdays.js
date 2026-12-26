// The buttons above the days of a schedule (templates/weekday_buttons.html): they tick the days, and show which of them it is now.
document.querySelectorAll("[data-weekday-buttons]").forEach(bar => {
    const form = bar.closest("form"), days = [...form.querySelectorAll("[name=weekdays]")];
    if (!days.length) return;
    // the days come first under their label, the buttons between the two
    const field = days[0].closest(".mb-3, fieldset"), first = days[0].closest("#id_weekdays") || days[0].closest(".form-check");
    if (field && first) first.before(bar);
    const chosen = () => days.filter(day => day.checked).map(day => day.value).join("");
    const draw = () => bar.querySelectorAll("button").forEach(button => {
        const on = button.dataset.days === chosen();
        button.classList.toggle("active", on);
        button.setAttribute("aria-pressed", on);
    });
    bar.addEventListener("click", event => {
        const button = event.target.closest("button");
        if (!button) return;
        for (const day of days) day.checked = button.dataset.days.includes(day.value);
        days[0].dispatchEvent(new Event("change", {bubbles: true}));
        draw();
    });
    form.addEventListener("change", draw);
    bar.hidden = false;
    draw();
});
