const closeConsole = document.getElementById("connection_button");
closeConsole.addEventListener("click", () => {
    if (parent !== window) {
        parent.postMessage("molnheim:close-console", location.origin);
    } else {
        window.close();
        // A tab opened manually may not allow scripts to close it.
        setTimeout(() => location.replace(closeConsole.dataset.return), 100);
    }
});
