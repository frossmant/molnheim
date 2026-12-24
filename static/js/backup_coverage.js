(() => {
    const filters = document.getElementById('coverage-filters');
    if (!filters) return;
    const state = document.getElementById('coverage-state');
    const search = document.getElementById('coverage-search');
    const drawn = () => [...document.querySelectorAll('#backup-coverage [data-coverage]')];  // read again while a backup runs
    const details = document.getElementById('backup-coverage');
    const saved = history.state?.coverage;
    if (saved) {
        state.value = saved.state;
        search.value = saved.search;
        details.open = saved.open;
    }
    function remember() {
        // Keep the scope while pending backup jobs refresh this history entry.
        const coverage = {state: state.value, search: search.value, open: details.open};
        history.replaceState({...history.state, coverage}, '');
    }
    function filter() {
        let count = 0;
        const rows = drawn();
        const term = search.value.trim().toLocaleLowerCase();
        for (const row of rows) {
            row.hidden = (state.value && !row.dataset.coverage.split(' ').includes(state.value)) ||
                !row.cells[1].textContent.toLocaleLowerCase().includes(term);
            if (!row.hidden) count++;
            else row.querySelector('[data-choose]').checked = false;  // one that is not seen is not backed up
        }
        remember();
        filters.querySelector('output').textContent = count + ' / ' + rows.length;
        document.getElementById('coverage-empty').hidden = count > 0;
        details.dispatchEvent(new Event('drawn'));
    }
    filters.querySelector('button').onclick = () => {
        state.value = search.value = '';
        filter();
    };
    state.onchange = search.oninput = filter;
    details.addEventListener('read-again', filter);
    details.addEventListener('toggle', remember);
    filters.hidden = false;
    filters.classList.add('d-flex');
    filter();
})();
