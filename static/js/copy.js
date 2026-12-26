// A button that copies the text of the element before it (common/copy.html). Without a secure context
// the browser gives no clipboard: the text is marked then, to copy it by hand.
document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-copy-text]");
    if (!button) return;
    const source = button.previousElementSibling, icon = button.firstElementChild;
    try {
        await navigator.clipboard.writeText(source.textContent.trim());
        icon.className = "bi bi-check-lg";
        button.title = button.dataset.copied;
        setTimeout(() => { icon.className = "bi bi-copy"; }, 2000);
    } catch {
        getSelection().selectAllChildren(source);
    }
});
