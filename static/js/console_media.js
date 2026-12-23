// The console's CD-ROM menu (console-menu.html): each drive with the ISO images
// it can take. Read when the menu opens; choosing one inserts it at once, and
// "No media" ejects the drive's.
(() => {
    const menu = document.getElementById("media_menu");
    const drives = document.getElementById("media_drives");
    const error = document.getElementById("media_error");

    async function read(url, options) {
        const response = await fetch(url, options);
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.detail || menu.dataset.failed);
        return data;
    }

    function show({drives: found, images}) {
        drives.replaceChildren(...found.map((drive, number) => {
            const label = document.createElement("label");
            label.className = "form-label d-block";
            label.textContent = `${menu.dataset.drive} ${number + 1} · ${drive.dev}`;
            const select = document.createElement("select");
            select.className = "form-select form-select-sm mt-1";
            select.dataset.dev = drive.dev;
            select.add(new Option(menu.dataset.empty, ""));
            // what the drive has may be in no pool the panel lists
            for (const image of new Set(drive.image ? [drive.image, ...images] : images)) select.add(new Option(image, image));
            select.value = drive.image;
            label.append(select);
            return label;
        }));
        if (!found.length) drives.textContent = menu.dataset.none;
    }

    async function load() {
        drives.textContent = menu.dataset.loading;
        error.textContent = "";
        try {
            show(await read(menu.dataset.url));
        } catch (err) {
            drives.textContent = "";
            error.textContent = err.message;
        }
    }

    document.getElementById("mediaMenuLink").addEventListener("show.bs.dropdown", load);
    menu.addEventListener("submit", (event) => event.preventDefault());
    menu.addEventListener("change", async (event) => {
        const body = new FormData(menu);
        body.set("dev", event.target.dataset.dev);
        body.set("media", event.target.value);
        drives.querySelectorAll("select").forEach((select) => { select.disabled = true; });
        error.textContent = "";
        try {
            show(await read(menu.dataset.setUrl, {method: "POST", body, headers: {"X-Requested-With": "XMLHttpRequest"}}));
        } catch (err) {
            await load();  // the drives as they are
            error.textContent = err.message;
        }
    });
})();
