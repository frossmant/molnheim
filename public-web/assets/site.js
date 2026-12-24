// Copy buttons: shown only where the browser can copy.
if (navigator.clipboard) {
    for (const button of document.querySelectorAll('[data-copy]')) {
        button.hidden = false;
        button.addEventListener('click', async () => {
            try {
                await navigator.clipboard.writeText(button.previousElementSibling.textContent);
                button.textContent = 'Copied';
            } catch {
                button.textContent = 'Select the text and copy it';
            }
            setTimeout(() => { button.textContent = 'Copy'; }, 2000);
        });
    }
}
