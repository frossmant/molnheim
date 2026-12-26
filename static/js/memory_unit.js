// Another unit beside a memory field (memory_field.html) leaves the amount as it was.
document.addEventListener('change', event => {
    const unit = event.target;
    if (!unit.matches?.('[data-memory-unit]')) return;
    const field = unit.previousElementSibling;
    if (field.value) field.value = unit.value === 'GB' ? field.valueAsNumber / 1024 : field.valueAsNumber * 1024;
    field.dispatchEvent(new Event('input', {bubbles: true}));
});
