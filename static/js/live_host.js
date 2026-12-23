(() => {
    const target = document.getElementById("live-sample");
    const button = document.getElementById("pause-live");
    const status = document.getElementById("live-status");
    const series = {cpu: [], memory: []};
    let paused = false;
    async function read() {
        try {
            const response = await panelFetch(location.pathname + "?sample=1");
            const doc = new DOMParser().parseFromString(await response.text(), "text/html");
            return doc.body;
        } catch {
            return null;
        }
    }
    const timer = pollWhileVisible(5000, read, body => {
        if (paused || document.hidden) return;
        const values = body?.querySelector("[data-cpu]")?.dataset;
        if (!values) {
            status.textContent = (body?.querySelector("[data-probe-error]")?.textContent || status.dataset.unavailable) +
                " Retrying. Previous readings may be stale.";
            return;
        }
        for (const [key, history] of Object.entries(series)) {
            if (!values[key]) continue;
            history.push(Number(values[key]));
            if (history.length > 60) history.shift();
            const pts = history.map((value, i) => [(60-history.length+i)*10, 100-value].join(","));
            document.getElementById(key + "-trend").setAttribute("points", pts.join(" "));
        }
        const scroll = [...target.querySelectorAll(".table-responsive")].map(table => table.scrollLeft);
        target.replaceChildren(...body.childNodes);
        target.querySelectorAll(".table-responsive").forEach((table, i) => { table.scrollLeft = scroll[i] || 0; });
        status.textContent = status.dataset.updated + " " + new Date().toLocaleTimeString();
    }, 0);
    button.addEventListener("click", () => {
        paused = !paused;
        button.textContent = paused ? button.dataset.resume : button.dataset.pause;
        button.setAttribute("aria-pressed", String(paused));
        status.textContent = paused ? status.dataset.paused : status.dataset.reading;
        if (paused) timer.stop();
        else timer.start();
    });
})();
