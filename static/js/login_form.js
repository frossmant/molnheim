// The sign-in form: the eye button shows or hides the
// password, and a line says when Caps Lock is on. While the form is sent, its
// button shows it as every form's does (submit_busy.js).
(() => {
    const password = document.getElementById("id_password");
    if (!password) return;  // the page of the one-time code
    document.getElementById("btn-toggle-pwd").addEventListener("click", function () {
        const shown = password.type === "password";
        password.type = shown ? "text" : "password";
        const icon = document.getElementById("toggle-icon");
        icon.classList.toggle("bi-eye", !shown);
        icon.classList.toggle("bi-eye-slash", shown);
    });
    const caps = document.getElementById("caps-lock");
    for (const type of ["keydown", "keyup"]) password.addEventListener(type, event => {
        caps.classList.toggle("d-none", !event.getModifierState?.("CapsLock"));
    });
    // Caps Lock may change elsewhere: the line waits for the next key here
    password.addEventListener("blur", () => caps.classList.add("d-none"));
})();
