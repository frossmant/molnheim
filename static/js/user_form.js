// The user form (admin/user_form.html): a superuser needs no quota, groups or
// permissions, so they hide while Superuser is on; a limit's No limit box
// disables its number, which the server then keeps as -1.
// (a user manager who is no superuser does not get the switch)
const superuserSwitch = document.querySelector('input[name=is_superuser]');
superuserSwitch?.addEventListener('change', () => {
    document.querySelectorAll('[data-not-superuser]').forEach((section) => { section.hidden = superuserSwitch.checked; });
});
document.querySelectorAll('[data-no-limit]').forEach((box) => box.addEventListener('change', () => {
    document.getElementById(box.dataset.noLimit).disabled = box.checked;
}));
