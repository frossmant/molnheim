// Which VMs a schedule or group is for (templates/vm_choice.html): only the field of the way that is chosen shows; without this script all do.
document.querySelectorAll("[data-vm-choice]").forEach(box => {
    const form = box.closest("form");
    const show = () => {
        const chosen = box.querySelector("input:checked")?.value;
        for (const part of form.querySelectorAll("[data-choice]")) part.hidden = !part.dataset.choice.split(" ").includes(chosen);
    };
    box.addEventListener("change", show);
    show();
});
