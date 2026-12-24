// A link marked data-history-back goes back to the previous page.
document.addEventListener("click", function (event) {
    if (event.target.closest("[data-history-back]")) {
        event.preventDefault();
        // the frame of a panel has no history of its own (vm_panel.js): back would leave the page beneath
        if (document.body.hasAttribute("data-panel") && window.frameElement) window.frameElement.dispatchEvent(new CustomEvent("panel-back"));
        else history.back();
    }
});
