// A service check's form: the fields of the kind chosen, and an address of the VM taken with a click.
(() => {
    const form = document.getElementById('service-form'), kind = form.elements.kind;
    function shown() {
        for (const part of form.querySelectorAll('[data-kinds]')) part.hidden = !part.dataset.kinds.split(' ').includes(kind.value);
    }
    kind.addEventListener('change', shown);
    shown();
    for (const button of form.querySelectorAll('[data-address]')) {
        button.addEventListener('click', () => { form.elements.host.value = button.dataset.address; });
    }
})();
