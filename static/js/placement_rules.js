// Where the VMs may run is asked only for the rule that needs it
(() => {
    const kind = document.getElementById("rule-kind"), where = document.querySelector("[data-rule-only]");
    if (!kind || !where) return;
    const show = () => { where.hidden = !["prefer", "only", "never"].includes(kind.value); };
    kind.addEventListener("change", show);
    show();
})();
