// The group form (admin/group_form.html): the inventory's tree shows while
// "Chosen" is on. A parent selection includes every descendant.
const tree = document.getElementById('inventory-tree');
document.querySelectorAll('input[name=scope]').forEach((radio) => radio.addEventListener('change', () => {
    tree.hidden = radio.value !== 'chosen';
}));
// Only explicit selections are submitted. Removing a parent restores earlier choices.
function syncInventory() {
    for (const input of tree.querySelectorAll('input[type=checkbox]')) {
        const parent = input.closest('[data-scope-node]').parentElement.closest('[data-scope-node]');
        const inherited = Boolean(parent?.querySelector('input').checked);
        if (!input.disabled) input.dataset.explicit = String(input.checked);
        input.checked = inherited || input.dataset.explicit === 'true';
        input.disabled = inherited;
    }
}
tree.addEventListener('change', syncInventory);
syncInventory();
