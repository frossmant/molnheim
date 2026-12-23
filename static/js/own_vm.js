// The New virtual machine page of a user who is no superuser (instances/new_vm.html): another host
// loads its pools and networks, and a size fills in its numbers.
document.getElementById('place').addEventListener('change', (event) => event.target.form.submit());
document.querySelectorAll('[data-vcpu]').forEach((button) => button.addEventListener('click', () => {
    document.getElementById('id_vcpu').value = button.dataset.vcpu;
    document.getElementById('id_memory').value = Number(button.dataset.memory) / 1024;
    document.getElementById('id_hdd_size').value = button.dataset.disk;
}));
