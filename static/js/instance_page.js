// The VM page (instance.html and its tabs). Page-wide values are data
// attributes of #vm-summary; the others are on the element they belong to.
(function () {
    var summary = document.getElementById("vm-summary");

    const guestIcon = document.getElementById("guest-os-icon");
    if (guestIcon && summary && summary.dataset.osinfoUrl) {
        $.getJSON(summary.dataset.osinfoUrl, {icon: 1}, function (data) {
            const version = document.getElementById("guest-agent-version");
            if (version && data.agent_version) version.textContent = " · " + data.agent_version;
            const system = document.getElementById('guest-system');
            if (system && (data.os || data.label)) {
                system.lastElementChild.textContent = data.os || data.label;
                system.hidden = false;
            }
            if (!data.src) return;
            guestIcon.alt = guestIcon.title = data.label;
            guestIcon.onload = function () { guestIcon.hidden = false; };
            guestIcon.src = data.src;
            // the page shows it while a job holds the VM too, when the guest is not asked
            try { sessionStorage.setItem("os-icon:" + guestIcon.dataset.kept, JSON.stringify([data.src, data.label])); } catch { /* no storage */ }
        });
    }

    function openOperation(trigger) {
        if (document.querySelector("#vm-job [data-restarting]")) return;
        const dialog = document.getElementById(trigger.getAttribute("aria-controls"));
        bootstrap.Modal.getOrCreateInstance(dialog).show(trigger);
        // opened by the address: the browser takes the focus to the page once it has loaded
        if (document.readyState !== "complete") window.addEventListener("load", () => setTimeout(() => {
            if (dialog.classList.contains("show") && !dialog.contains(document.activeElement)) dialog.focus();
        }), {once: true});
    }
    document.querySelectorAll("[data-operation]").forEach(trigger => {
        trigger.addEventListener("click", () => openOperation(trigger));
    });
    document.querySelectorAll(".vm-operation").forEach(dialog => {
        dialog.addEventListener("shown.bs.modal", event => {
            if (event.target !== dialog) return;  // one opened from within it
            // in the panel of a list the dialog covers the page: what a save says is told in it
            if (document.body.hasAttribute("data-panel")) dialog.querySelector(".modal-body").prepend(document.getElementById("messages"));
            dialog.returnFocus = event.relatedTarget?.closest(".dropdown")?.querySelector("[data-bs-toggle=dropdown]") || event.relatedTarget || dialog.returnFocus;
        });
        dialog.addEventListener("hidden.bs.modal", event => {
            if (event.target !== dialog) return;
            // closed, it stays closed when the page is read again
            const pane = location.hash.length > 1 && document.getElementById(location.hash.slice(1));
            if (pane && dialog.contains(pane)) history.replaceState(null, "", location.pathname + location.search);
            dialog.returnFocus?.focus();
            // the page is the panel of a list (vm_panel.js): that closes with it
            if (document.body.hasAttribute("data-panel")) window.frameElement?.dispatchEvent(new CustomEvent("panel-close"));
        });
        dialog.querySelectorAll(".modal").forEach(inner => inner.addEventListener("keydown", event => {
            if (event.key === "Escape") event.stopPropagation();  // closes the inner one alone
        }));
    });
    const removeVM = document.querySelector("[data-delete-dialog]");
    removeVM?.addEventListener("click", event => {
        if (event.ctrlKey || event.metaKey || event.shiftKey) return;
        event.preventDefault();
        const dialog = document.getElementById("delete-dialog");
        const body = dialog.querySelector(".modal-body");
        async function read() {
            body.replaceChildren();
            const notice = panelFeedback.notice(body);
            panelFeedback.loading(notice);
            try {
                const review = await panelFeedback.fragment(removeVM.href, "#delete-review");
                review.querySelectorAll("a.btn").forEach(cancel => {
                    const button = document.createElement("button");
                    button.type = "button";
                    button.className = cancel.className;
                    button.textContent = cancel.textContent;
                    button.dataset.bsDismiss = "modal";
                    cancel.replaceWith(button);
                });
                if (notice.isConnected) body.replaceChildren(review);
            } catch {
                panelFeedback.failed(notice, read);
            }
        }
        bootstrap.Modal.getOrCreateInstance(dialog).show(removeVM);
        read();
    });

    // Open the tab whose control targets "#<pane id>"
    function show_tab(target) {
        var controls = document.querySelectorAll('[data-bs-target], a[data-bs-toggle][href]');
        for (var i = 0; i < controls.length; i++) {
            var c = controls[i];
            if ((c.getAttribute('data-bs-target') || c.getAttribute('href')) === target) {
                if (c.hasAttribute("data-operation")) openOperation(c);
                else bootstrap.Tab.getOrCreateInstance(c).show();
                return;
            }
        }
    }

    function on(id, event, handler) {
        var element = document.getElementById(id);
        if (element) element.addEventListener(event, handler);
    }

    // the VM's screen: read now and every 10 s while the page is in view, one read at a time; a frame
    // replaces the shown one once it has fully come, and the screen is hidden while there is none
    var screen = document.getElementById("vm-screen");
    if (screen) {
        var shown = screen.querySelector("img");
        var reading = false;
        var read_screen = function () {
            if (reading || document.hidden) return;
            reading = true;
            var frame = new Image();
            frame.alt = shown.alt;
            frame.onload = function () { shown.replaceWith(frame); shown = frame; screen.hidden = false; screen.classList.remove("vm-screen-waiting"); reading = false; };
            frame.onerror = function () { screen.hidden = true; reading = false; };
            frame.src = screen.dataset.screenUrl + "?t=" + Date.now();
        };
        read_screen();
        setInterval(read_screen, 10000);
    }

    // the guest OS details, read through the guest agent
    function load_osinfo() {
        var error = $('#osinfo-error');
        var silent = error[0].dataset.silent;
        $.getJSON(summary.dataset.osinfoUrl, function (data) {
            error.addClass('d-none');
            $('#oshostname').text(data['host-name'] || '');
            $('#osname').text(data.id || '');
            $('#osprettyname').text(data['pretty-name'] || '');
            $('#oskernelrelease').text(data['kernel-release'] || '');
            $('#oskernelversion').text(data['kernel-version'] || '');
            $('#osversion').text(data.version || '');
            $('#ostimezone').text(data.zone ? data.zone + " / " + data.offset : '');
            show_filesystems(data.filesystems || []);
            document.getElementById('osfilesystems-unread').hidden = (data.filesystems || []).length > 0;
        }).fail(function (xhr) {
            var message = xhr.responseJSON && xhr.responseJSON.error;
            error.text(message || silent).removeClass('d-none');
            show_filesystems([]);
            document.getElementById('osfilesystems-unread').hidden = true;  // the error says why
        });
    }
    // each file system: its mount point, type, and how full it is (a bar, amber from 85 %)
    function show_filesystems(filesystems) {
        var table = document.getElementById('osfilesystems');
        var body = table.tBodies[0];
        body.replaceChildren();
        filesystems.forEach(function (fs) {
            var row = body.insertRow();
            row.insertCell().textContent = fs.mountpoint;
            row.insertCell().textContent = fs.type;
            var used = row.insertCell();
            used.textContent = fs.used_text + " / " + fs.total_text;
            var bar = document.createElement('div');
            bar.className = 'progress mt-1';
            bar.style.setProperty('--bs-progress-height', '0.3rem');
            bar.setAttribute('role', 'progressbar');
            bar.setAttribute('aria-valuenow', fs.percent);
            bar.setAttribute('aria-valuemin', 0);
            bar.setAttribute('aria-valuemax', 100);
            bar.setAttribute('aria-label', fs.mountpoint);
            var fill = document.createElement('div');
            fill.className = 'progress-bar' + (fs.percent >= 85 ? ' bg-warning' : '');
            fill.style.width = fs.percent + '%';
            bar.appendChild(fill);
            used.appendChild(bar);
        });
        table.hidden = filesystems.length === 0;
    }
    function get_osinfo() {
        show_tab('#settings');
        show_tab('#osinfo');
        load_osinfo();
    }
    on("os-details-button", "click", get_osinfo);
    on("osinfo-tab", "click", get_osinfo);
    on("clone-button", "click", () => show_tab('#clone'));

    // Cloud-init: a template is a start for the VM's own user-data
    on("cloud-template-fill", "change", event => {
        const text = JSON.parse(document.getElementById("cloud-template-texts").textContent)[event.target.value];
        if (text) document.getElementById("cloud-user-data").value = text;
    });

    if (summary.dataset.vdiUrl) {
        on("access-tab", "shown.bs.tab", async function () {
            const link = document.getElementById("vdi_url");
            if (!link || link.dataset.loaded) return;
            try {
                const url = await (await panelFetch(summary.dataset.vdiUrl)).text();
                if (!/^(vnc|spice):\/\//i.test(url)) return;
                document.getElementById("vdi_url_input").value = url;
                link.href = url;
                link.dataset.loaded = "1";
            } catch {
                link.removeAttribute("href");
            }
        });
    }

    const backupForm = document.getElementById("backup-create");
    if (backupForm) {
        const warning = document.getElementById("backup-check");
        const notice = document.getElementById("backup-request");
        const submit = backupForm.querySelector("button[type=submit]");
        backupForm.addEventListener("submit", async event => {
            if (!window.resourceJobPanel) return;
            event.preventDefault();
            if (backupForm.hasAttribute("aria-busy") || submit.disabled) return;
            backupForm.setAttribute("aria-busy", "true");
            submit.disabled = true;
            notice.hidden = false;
            notice.textContent = notice.dataset.sending;
            try {
                const response = await fetch(backupForm.action, {
                    method: "POST", body: new FormData(backupForm), redirect: "error",
                    headers: {"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
                    signal: AbortSignal.timeout(30000)
                });
                if (response.status === 401) sessionEnd();
                const data = await response.json();
                if (response.status !== 202 || !data.job) {
                    notice.textContent = data.error || notice.dataset.unknown;
                    return;
                }
                backupForm.hidden = true;
                backupForm.elements.submission_key.value = data.next_key;
                const link = document.createElement("a");
                link.href = data.url;
                link.textContent = notice.dataset.accepted;
                notice.replaceChildren(link);
                window.resourceJobPanel.track(data.job);
            } catch {
                // A lost response can still mean admission. Keep the key for an idempotent retry.
                notice.textContent = notice.dataset.unknown;
            } finally {
                submit.disabled = false;
                backupForm.removeAttribute("aria-busy");
            }
        });
        async function checkBackup() {
            if (backupForm.hasAttribute("aria-busy")) return;
            backupForm.setAttribute("aria-busy", "true");
            notice.hidden = backupForm.hidden = warning.hidden = true;
            const spinner = document.getElementById("backup-spinner");
            spinner.hidden = false;
            let problem = warning.dataset.error;
            try {
                const response = await panelFetch(location.pathname + "?fragment=backup-check", AbortSignal.timeout(15000));
                const data = await response.json();
                if (response.ok && typeof data.problem === "string") problem = data.problem;
            } catch {
                // Keep the action unavailable until a successful check.
            } finally {
                spinner.hidden = true;
                backupForm.removeAttribute("aria-busy");
            }
            warning.querySelector("span").textContent = problem;
            warning.hidden = !problem;
            backupForm.hidden = Boolean(problem);
        }
        on("backups-dialog", "show.bs.modal", event => { if (event.target.id === "backups-dialog") checkBackup(); });
        warning.querySelector("button").addEventListener("click", checkBackup);
    }

    // a switch whose form is sent as soon as it is flipped
    document.querySelectorAll("[data-submit-on-change]").forEach(function (input) {
        input.addEventListener("change", function () { input.form.submit(); });
    });

    // a form of switches: Save waits for a change
    document.querySelectorAll("form[data-save-changed]").forEach(function (form) {
        const button = form.querySelector("[type=submit]");
        const state = () => [...form.elements].map(field => field.matches("[type=checkbox],[type=radio]") ? field.checked : field.value).join("|");
        const was = state();
        button.disabled = true;
        form.addEventListener("change", () => { button.disabled = state() === was; });
    });

    // on a phone the tabs are one row to swipe: the open one is brought into it
    on("navbtn", "shown.bs.tab", event => {
        const strip = event.currentTarget;
        if (strip.contains(event.target)) strip.scrollLeft = event.target.offsetLeft - (strip.clientWidth - event.target.offsetWidth) / 2;
    });

    // a memory snapshot freezes the guest by itself: the freeze option waits
    // until memory is unchecked, then is what it was
    document.getElementById("snapshots")?.addEventListener("change", function (event) {
        const memory = event.target;
        if (memory.id !== "snapshot-memory") return;
        var quiesce = document.getElementById('snapshot-quiesce');
        if (!quiesce.dataset.offered) return;
        if (memory.checked) quiesce.dataset.was = quiesce.checked;
        quiesce.disabled = memory.checked;
        quiesce.checked = !memory.checked && quiesce.dataset.was !== 'false';
    });

    // the Add disk dialog: the form goes where the chosen source is made,
    // and an existing volume is chosen from the volumes of its pool
    var addvol = document.getElementById('addvol');
    if (addvol) {
        var addvolForm = document.getElementById('addvol-form');
        choiceDialog(addvol, 'disk_source', function (source) {
            addvolForm.action = addvolForm.dataset[source];
        });
    }
    var pool = document.getElementById("selected_storage");
    if (pool) {
        pool.addEventListener("change", async function () {
            const selected = pool.value;
            const volumes = document.getElementById("vols");
            volumes.replaceChildren();
            try {
                const response = await panelFetch(pool.dataset.volumesUrl.replace("__pool__", encodeURIComponent(selected)));
                const data = await response.json();
                if (selected === pool.value) volumes.replaceChildren(...data.vols.map(name => new Option(name, name)));
            } catch {
                // A failed request must not leave the previous pool's options selected.
            }
        });
    }

    // MAC addresses and names of a clone or a new NIC
    function random_mac(name) {
        $.getJSON(summary.dataset.randomMacUrl, function (data) {
            $('input[name="' + name + '"]').val(data['mac']);
        });
    }
    document.querySelectorAll("[data-random-mac]").forEach(function (button) {
        button.addEventListener("click", function () { random_mac(button.dataset.randomMac); });
    });
    var cloneName = document.getElementById("clone_name");
    // the DHCP host entry of the clone's name holds one address: the first NIC's
    function guess_mac_address() {
        const name = cloneName.value.trim();
        const field = document.getElementById("clone-net-mac-0");
        const original = field.value;
        const help = document.getElementById("clone-name-help");
        if (!name || name === "." || name === "..") {
            help.textContent = help.dataset.first;
            return;
        }
        help.textContent = help.dataset.checking;
        $.getJSON(cloneName.dataset.guessMacUrl.replace("__name__", encodeURIComponent(name)) + "?reserved=1", function (data) {
            if (cloneName.value.trim() !== name || field.value !== original) {
                help.textContent = help.dataset.changed;
                return;
            }
            if (data.mac) field.value = data.mac;
            help.textContent = data.mac ? help.dataset.applied :
                help.dataset.missing;
        }).fail(() => { help.textContent = help.dataset.failed; });
    }
    // each disk of the clone is named after the clone
    function update_clone_disk_name(new_vname) {
        var vname = cloneName.dataset.source;
        document.querySelectorAll("input[data-image]").forEach(function (input) {
            var disk_name = input.dataset.image;
            var disk_dot = disk_name.split('.');
            var disk_dot_suffix = disk_dot[disk_dot.length - 1];
            var image;
            if (disk_name.startsWith(vname)) {
                image = disk_name.replace(vname, new_vname);
            } else if (disk_name.lastIndexOf('.') > -1 && disk_dot_suffix.length <= 7) {
                disk_dot.pop();
                image = new_vname + "-" + disk_dot.join('-') + "." + disk_dot_suffix;
            } else {
                // a volume of an LVM pool has no extension: two of them keep their names apart
                image = new_vname + "-" + disk_name;
            }
            input.value = image;
        });
    }
    function guess_clone_name() {
        var help = $('#clone-name-help');
        var noName = help[0].dataset.noName;
        const before = cloneName.value;
        $.getJSON(cloneName.dataset.guessUrl, function (data) {
            if (before !== cloneName.value) return;
            // a free name of the DHCP file, if there is one
            if (!data.name) {
                help.text(noName);
                return;
            }
            help.text('');
            cloneName.value = data['name'].split(".")[0];
            update_clone_disk_name(cloneName.value);
            help.text(help[0].dataset.suggested);
        }).fail(() => help.text(help[0].dataset.manual));
    }
    if (cloneName) {
        cloneName.addEventListener("input", function () { update_clone_disk_name(cloneName.value); });
        on("guess-clone-name", "click", guess_clone_name);
        on("guess-clone-mac", "click", guess_mac_address);
        update_clone_disk_name(cloneName.value);
    }
    // every NIC of the clone a new address: one the VM has would clash with it
    document.querySelectorAll("[data-new-mac]").forEach(function (input) { random_mac(input.name); });

    // the boot order: the devices of #boot-chain in turn, as "disk:vda,cdrom:sda"; each moves on its own
    var chain = document.getElementById("boot-chain");
    if (chain) {
        var spare = document.getElementById("boot-spare");
        var refresh = function () {
            var nodes = Array.from(chain.children);
            document.getElementById("bootorder").value = nodes.map(function (node) { return node.dataset.bootValue; }).join(",");
            document.getElementById("boot-chain-empty").hidden = nodes.length > 0;
            nodes.forEach(function (node, i) {
                node.querySelector('[data-boot="up"]').disabled = i === 0;
                node.querySelector('[data-boot="down"]').disabled = i === nodes.length - 1;
            });
        };
        document.getElementById("boot_opt").addEventListener("click", function (event) {
            var button = event.target.closest("[data-boot]");
            if (!button) return;
            var node = button.closest(".boot-node");
            var action = button.dataset.boot;
            if (action === "up") chain.insertBefore(node, node.previousElementSibling);
            if (action === "down") chain.insertBefore(node.nextElementSibling, node);
            if (action === "remove") spare.prepend(node);
            if (action === "add") chain.append(node);
            refresh();
            // the keyboard stays on the device that moved
            var same = { up: "up", down: "down", remove: "add", add: "remove" }[action];
            var target = node.querySelector('[data-boot="' + same + '"]');
            if (target.disabled) target = node.querySelector('.boot-chain-only [data-boot]:not([disabled])');
            target.focus();
        });
        refresh();
    }

    // forms whose choices are read from the host: loaded once, when their tab first opens
    function loadWithTab(id, pane, dialog) {
        var box = document.getElementById(id);
        if (!box) return;
        const trigger = dialog || document.querySelector('[data-bs-target="' + pane + '"]');
        let requestId = 0;
        let finding;
        async function load(event) {
            if (dialog && event?.type === "show.bs.modal") {
                // A cancelled confirmation reopens the existing snapshot form.
                if (id === "snapshots" && !event.relatedTarget && box.dataset.loaded) return;
                finding = event.relatedTarget?.dataset.finding;
                delete box.dataset.loaded;
                box.replaceChildren();
            }
            if (box.dataset.loaded) return;
            box.dataset.loaded = "true";
            const notice = panelFeedback.notice(box);
            panelFeedback.loading(notice);
            const current = ++requestId;
            try {
                const url = new URL(box.dataset.url, location.href);
                if (finding) url.searchParams.set("finding", finding);
                const response = await panelFetch(url, AbortSignal.timeout(45000));
                const html = await response.text();
                if (current !== requestId) return;
                if (!html.trim()) throw Error();
                box.innerHTML = html;
                box.dispatchEvent(new Event("loaded"));
            } catch {
                if (current !== requestId) return;
                delete box.dataset.loaded;
                panelFeedback.failed(notice, load, box.dataset.failed);
            }
        }
        trigger.addEventListener(dialog ? "show.bs.modal" : "shown.bs.tab", load);
    }
    loadWithTab("snapshots", null, document.getElementById("snapshots-dialog"));
    loadWithTab("processor-form", "#processor");
    loadWithTab("host-devices", "#hostdevs");
    const fixes = document.getElementById("fix-dialog");
    if (fixes) {
        loadWithTab("suggested-fixes", null, fixes);
        if (location.hash === "#optimize") bootstrap.Modal.getOrCreateInstance(fixes).show();
    } else if (location.hash === "#optimize") {
        // nothing left to change here: what the list told of is among the notifications, if anywhere
        history.replaceState(history.state, "", document.getElementById("vm-notifications") ? "#vm-notifications" : location.pathname);
    }

    // Apply waits for a chosen change
    on("suggested-fixes", "loaded", function () {
        var form = this.querySelector("[data-fixes]");
        if (!form) return;
        var update = function () { form.querySelector("[type=submit]").disabled = !form.querySelector("[name=fix]:checked"); };
        form.addEventListener("change", update);
        update();
    });

    // the Migrate tab's disks: loaded for the chosen destination when the tab opens or the choice changes
    // the form is not sent until the disks of the chosen destination are shown
    var migratePlan = document.getElementById("migrate-plan");
    var migrateCompute = document.getElementById("migrate_compute");
    var migrateLoading = null;
    // what is chosen, beside the closed options' heading
    const migrateOptions = document.getElementById("migrate-options");
    function showMigrateOptions() {
        for (const id of ["autoconverge", "compress"]) {  // how a live migration moves the memory
            const option = document.getElementById(id);
            if (option) option.disabled = !document.getElementById("vm_live_migrate").checked;
        }
        const chosen = [...migrateOptions.querySelectorAll("input:checked:enabled")].map(input => input.labels[0].textContent);
        migrateOptions.querySelector("[data-chosen]").textContent = chosen.join(" · ");
    }
    migrateOptions?.addEventListener("change", showMigrateOptions);
    function loadMigratePlan() {
        const leaves = document.getElementById("migrate-leaves");
        if (leaves) leaves.hidden = !migrateCompute.selectedOptions[0]?.hasAttribute("data-leaves");
        if (!migrateCompute.value) return;
        var live = document.getElementById("vm_live_migrate");
        if (live) {
            var outside = !migrateCompute.selectedOptions[0].hasAttribute("data-peer");
            var help = document.getElementById("cluster-help");
            help.hidden = !outside;
            if (outside) live.closest("details").open = true;
            // Keep the requested transfer mode. Pausing a VM requires an explicit choice.
            live.onchange = function () {
                live.setCustomValidity(outside && live.checked ? help.textContent : "");
            };
            live.onchange();
        }
        if (migrateLoading) migrateLoading.abort();
        var loading = migrateLoading = new AbortController();
        var submit = migratePlan.closest("form").querySelector('button[name="migrate"]');
        submit.disabled = true;
        const notice = panelFeedback.notice(migratePlan);
        panelFeedback.loading(notice, migratePlan.dataset.checkingDisks);
        panelFetch(migratePlan.dataset.url + "?compute_id=" + encodeURIComponent(migrateCompute.value),
              AbortSignal.any([loading.signal, AbortSignal.timeout(60000)])).then(function (response) {
            if (!response.ok) throw new Error(response.statusText);
            return response.text();
        }).then(function (html) {
            if (loading.signal.aborted) return;
            migratePlan.innerHTML = html;
            if (!migratePlan.querySelector('[data-migration-check]')) throw Error();
            // a destination that did not answer, or a disk that cannot go there
            submit.disabled = migratePlan.querySelector("[data-refused]") !== null;
        }).catch(function () {
            if (loading.signal.aborted) return;  // another destination was chosen
            panelFeedback.failed(panelFeedback.notice(migratePlan), loadMigratePlan, migratePlan.dataset.disksFailed);
        });
    }
    // the destinations that cannot be chosen (unreachable, or this host under
    // another record) are marked first; then the disks of the first one left
    function loadMigrateTargets() {
        var submit = migratePlan.closest("form").querySelector('button[name="migrate"]');
        submit.disabled = true;
        migrateCompute.disabled = true;  // no disks are checked for a host before the hosts are
        const notice = panelFeedback.notice(migratePlan);
        panelFeedback.loading(notice, migratePlan.dataset.checkingHosts);
        panelFetch(migratePlan.dataset.targetsUrl, AbortSignal.timeout(60000)).then(function (response) {
            if (!response.ok) throw new Error(response.statusText);
            return response.json();
        }).then(function (refused) {
            migrateCompute.disabled = false;
            Array.prototype.forEach.call(migrateCompute.options, function (option) {
                if (refused[option.value]) {
                    option.disabled = true;
                    option.textContent = refused[option.value];  // it names the host
                }
            });
            var first = Array.prototype.find.call(migrateCompute.options, function (option) { return !option.disabled; });
            if (!first) {
                migratePlan.textContent = migratePlan.dataset.noHost;
                return;
            }
            if (migrateCompute.selectedOptions[0].disabled) migrateCompute.value = first.value;
            loadMigratePlan();
        }).catch(function () {
            panelFeedback.failed(notice, loadMigrateTargets, migratePlan.dataset.hostsFailed);
        });
    }
    if (migratePlan && migrateCompute) {
        document.getElementById("migrate-dialog").addEventListener("shown.bs.modal", function () {
            migratePlan.closest("form").reset();
            showMigrateOptions();
            for (const option of migrateCompute.options) {
                option.disabled = false;
                option.textContent = option.dataset.original ||= option.textContent;
            }
            loadMigrateTargets();
        });
        migrateCompute.addEventListener("change", loadMigratePlan);
    }

    document.querySelectorAll("[data-filter-devices]").forEach(input => {
        const devices = input.closest("section").querySelectorAll("article.list-group-item");
        input.addEventListener("input", () => {
            const query = input.value.trim().toLowerCase();
            for (const device of devices) {
                device.hidden = !device.textContent.toLowerCase().includes(query);
            }
        });
    });

    on("template-link", "click", event => {
        event.preventDefault();
        restoreInstanceTab(document, "#options", show_tab, load_osinfo);
        document.getElementById("is_template")?.focus();
    });

    // A user can switch tabs after following a shortcut. Selecting the same
    // shortcut again would leave the URL unchanged and fire no hashchange.
    ["tree-actions", "vm-summary", "vm-notifications", "vm-meters"].forEach(id => document.getElementById(id)?.addEventListener("click", event => {
        const link = event.target.closest("a");
        if (link?.hash && link.href === location.href && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
            event.preventDefault();
            openSection();
        }
    }));

    // what was in a hidden pane when the browser looked for it is brought into view
    function openSection() {
        restoreInstanceTab(document, location.hash, show_tab, load_osinfo);
        const target = location.hash.length > 1 && document.getElementById(location.hash.slice(1));
        if (!target) return;
        const isPane = target.classList.contains("tab-pane");
        if (isPane && target.closest(".vm-operation")) {  // its dialog opens at the top, with its menu
            target.closest(".modal-body").scrollTop = 0;
            return;
        }
        // the notifications are a part of the Overview tab
        const holder = isPane ? null : target.closest(".tab-pane");
        if (holder) restoreInstanceTab(document, "#" + holder.id, show_tab, load_osinfo);
        if (holder || isPane && target.getBoundingClientRect().top < summary.getBoundingClientRect().bottom) target.scrollIntoView();
    }

    // the tab a redirect points to; a template opens on its clone form
    window.addEventListener("hashchange", openSection);
    restoreInstanceTab(document, location.hash || summary.dataset.opensOn, show_tab, load_osinfo);
    // none open (a template has no Access tab): the first section the page has
    if (!document.querySelector("#navbtn [role=tab].active")) {
        var first = document.querySelector("#navbtn [role=tab]");
        if (first) { show_tab(first.getAttribute("data-bs-target")); }
    }
    // the address follows the tab, so that the page opens there again when it is read again, also after a job
    document.querySelectorAll("#navbtn [role=tab]").forEach(tab => {
        tab.addEventListener("shown.bs.tab", () => history.replaceState(history.state, "", tab.dataset.bsTarget));
        if (tab.dataset.bsTarget === location.hash) addEventListener("load", () => setTimeout(() => window.scrollTo(0, 0)));  // not to the pane, past the VM's name
    });
})();
