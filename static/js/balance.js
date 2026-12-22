// Recalculate exclusions across clusters without submitting a migration.
const form = document.getElementById("balance-form");
document.addEventListener("change", function (event) {
    if (form && event.target.form === form && event.target.name === "vm") {
        form.submit();
    }
});
