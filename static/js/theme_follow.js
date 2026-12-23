// A theme that follows the computer: before the page is drawn, and as the computer's mode changes.
(() => {
    const {light, dark} = document.currentScript.dataset;
    const query = matchMedia('(prefers-color-scheme: dark)');
    function apply() {
        document.documentElement.dataset.panelTheme = query.matches ? dark : light;
        if (query.matches) document.documentElement.dataset.bsTheme = 'dark';
        else delete document.documentElement.dataset.bsTheme;
    }
    // the charts drawn already take the new colours
    function charts() {
        if (!window.Chart) return;
        const style = getComputedStyle(document.body), text = style.color, line = style.getPropertyValue('--bs-border-color').trim();
        Chart.defaults.color = text;
        Chart.defaults.borderColor = line;
        for (const chart of Object.values(Chart.instances)) {
            chart.options.color = text;
            for (const scale of Object.values(chart.options.scales || {})) {
                if (scale.ticks) scale.ticks.color = text;
                if (scale.grid) scale.grid.color = line;
            }
            chart.update('none');
        }
    }
    apply();
    query.addEventListener('change', () => { apply(); setTimeout(charts, 200); });
})();
