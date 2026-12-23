// The group form (admin/group_form.html): the inventory's tree shows while
// "Chosen" is on, and a cluster's list of VMs opens where one is chosen.
const tree = document.getElementById('inventory-tree');
document.querySelectorAll('input[name=scope]').forEach((radio) => radio.addEventListener('change', () => {
    tree.hidden = radio.value !== 'chosen';
}));
tree.querySelectorAll('details').forEach((list) => { list.open = Boolean(list.querySelector('input:checked')); });
