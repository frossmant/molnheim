// The profile's choices of how the panel looks (data-autosave): shown and saved as they are chosen.
(() => {
    const theme = document.getElementById('personal-theme');
    const computer = matchMedia('(prefers-color-scheme: dark)');
    function drawTheme() {
        const pair = document.getElementById('theme-pair');
        pair.hidden = theme.value !== 'auto';
        let name = theme.value || theme.options[0].dataset.default;
        if (name === 'auto') name = pair.querySelector(computer.matches ? '[name=theme_dark]' : '[name=theme_light]').value;
        const option = [...theme.options].find(option => option.value === name);
        applyTheme(name, Boolean(option?.hasAttribute('data-dark')));
    }
    let touched = false;
    computer.addEventListener('change', () => { if (touched && theme.value === 'auto') drawTheme(); });

    for (const form of document.querySelectorAll('form[data-autosave]')) {
        const status = document.getElementById(form.dataset.autosave);
        let timer, fade, last = Promise.resolve();
        async function save() {
            try {
                const response = await fetch(form.action, {
                    method: 'POST', body: new FormData(form), signal: AbortSignal.timeout(15000),
                    headers: {'X-Requested-With': 'XMLHttpRequest'}
                });
                if (response.status === 401) sessionEnd();
                const answer = response.redirected ? {} : await response.json();
                if (!answer.saved) return failed(answer.error);
                window.frameElement?.dispatchEvent(new CustomEvent('panel-changed'));  // the page beneath looks so too
                if (form.hasAttribute('data-reloads')) return location.reload();  // the words of the whole page
                panelFeedback.clear(status);
                status.textContent = '✓ ' + form.dataset.saved;
                clearTimeout(fade);
                fade = setTimeout(() => { status.textContent = ''; }, 2500);
            } catch { failed(); }
        }
        const queue = () => { last = last.then(save); };  // one at a time: the last choice is the one kept
        function failed(error) {
            clearTimeout(fade);
            panelFeedback.failed(status, queue, form.dataset.failed + (error ? ' ' + error : ''));
        }
        form.addEventListener('change', () => {
            if (form.contains(theme)) { touched = true; drawTheme(); }
            clearTimeout(timer);
            timer = setTimeout(queue, 250);  // past the choices an arrow key goes through
        });
    }
})();
