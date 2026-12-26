// The search box of a list page, and the instance list's state list.
//
// A row (a table row, or another element with data-search, such as a card)
// shows when its text contains the search, in any case: plain text, not a
// pattern. A row with data-search is searched in that text only, not in its
// buttons and menus. With a state list, the row's [data-state] must
// be the chosen state too; with tag pills (#tag-pills, #tag-filter), the chosen tag
// one of the row's data-tags (names split by spaces), or "-" none of them.
// A tag's badge ([data-tag-filter]) chooses its pill; a row's "…"
// ([data-show-tags]) shows its other tags. In a grouped list a search for a group's host
// shows all of its rows, and its header row (data-group-header) shows while
// any of its rows does. A page's #no-match shows while no row does. The
// search is remembered for a day, per page, unless its box has data-forget.
//
// The instance list's state pills (#state-pills) set the state; each one's
// [data-count-state] counts the VMs of its state the search finds (its
// state left aside, the tag not), "" all of them; a tag's pill's [data-count-tag]
// the rows with its tag ("-" none) the search and the state find. A pill with none
// is hidden unless chosen; the chosen state and tag are remembered as the search is, so that a
// list the poll reloads keeps it. #filter-status tells screen readers how
// many VMs match, collapsed hosts' VMs too.

// text as it is compared: without case and accents, whatever the browser's
// language ("İSTANBUL", "istanbul" and "Istanbul" are one; so are "ş" and "s")
function fold(text) {
    return text.normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/ı/g, "i");
}

// each count (selector, its value in dataset[key]) shows how many rows counts has for
// its value; its pill is hidden with none, unless chosen or "" (all)
function showCounts(doc, selector, key, counts, chosen) {
    doc.querySelectorAll(selector).forEach(function (count) {
        var value = count.dataset[key];
        var n = counts[value] || 0;
        count.textContent = n;
        count.parentElement.hidden = n === 0 && value !== "" && value !== chosen;
    });
}

function filterTable(doc) {
    var text = fold(doc.getElementById("filter").value);
    var states = doc.getElementById("state-filter");
    var state = states ? states.value : "";
    var tags = doc.getElementById("tag-filter");
    var tag = tags ? tags.value : "";
    var favorites = doc.getElementById("favorites");
    var onlyFavorites = favorites && favorites.getAttribute("aria-pressed") === "true";
    var noticed = doc.getElementById("noticed");
    var restart = doc.getElementById("restart-filter")?.value || "", power = doc.getElementById("power-filter")?.value || "";
    var onlyNoticed = noticed && noticed.getAttribute("aria-pressed") === "true";
    var anyShown = false, anyRow = false;
    // by tag name: no names of an object's own ("constructor") to start with
    var counts = {"": 0}, tagCounts = Object.create(null), vms = 0, shownVms = 0;
    doc.querySelectorAll(".searchable").forEach(function (group) {
        var host = group.dataset.host;
        var hostMatches = host !== undefined && fold(host).includes(text);
        var header = null, shown = false;
        group.querySelectorAll("tr, [data-search], [data-group-header]").forEach(function (row) {
            if (row.hasAttribute("data-group-header")) {
                header = row;
                return;
            }
            anyRow = true;
            var mark = row.querySelector("[data-state]");
            var searched = row.dataset.search !== undefined ? row.dataset.search : row.textContent;
            var rowTags = row.dataset.tags || "";
            var tagged = !tag || (tag === "-" ? rowTags === "" : rowTags.split(" ").indexOf(tag) >= 0);
            var searchFound = (!onlyFavorites || row.dataset.starred === "true") && (!onlyNoticed || row.querySelector("[data-noticed]")) && (!restart || row.querySelector('[data-restart="' + restart + '"]')) && (!power || row.querySelector('[data-power-group="' + power + '"]')) && (hostMatches || fold(searched).includes(text));
            var found = searchFound && tagged;
            var inState = !state || (mark && mark.dataset.state === state);
            row.hidden = !(inState && found);
            if (row.dataset.tags !== undefined && searchFound && inState) {
                (rowTags ? rowTags.split(" ") : ["-"]).forEach(function (name) {
                    tagCounts[name] = (tagCounts[name] || 0) + 1;
                });
            }
            shown = shown || !row.hidden;
            if (mark) {
                vms += 1;
                shownVms += row.hidden ? 0 : 1;
                if (found) {
                    counts[""] += 1;
                    counts[mark.dataset.state] = (counts[mark.dataset.state] || 0) + 1;
                }
            }
        });
        if (header) {
            header.hidden = !shown;
        }
        anyShown = anyShown || shown;
    });
    if (doc.dispatchEvent && typeof CustomEvent !== "undefined") doc.dispatchEvent(new CustomEvent("panel-filter"));
    var noMatch = doc.getElementById("no-match");
    if (noMatch) {
        noMatch.hidden = anyShown || !anyRow;  // an empty list says so itself
    }
    showCounts(doc, "[data-count-state]", "countState", counts, state);
    showCounts(doc, "[data-count-tag]", "countTag", tagCounts, tag);
    // "…" of the tag pills: how many behind it the search and the state leave; with none, or once
    // it has shown them, it is hidden
    doc.querySelectorAll("[data-more-count]").forEach(function (count) {
        var button = count.parentElement, others = button.nextElementSibling;
        var n = others.querySelectorAll("[data-pill]:not([hidden])").length;
        count.textContent = n;
        button.hidden = !others.hidden || n === 0;
    });
    var status = doc.getElementById("filter-status");
    if (status) {
        status.textContent = status.dataset.text.replace("%(shown)s", shownVms).replace("%(all)s", vms);
    }
}

if (typeof module !== "undefined") {
    module.exports = {filterTable: filterTable, fold: fold};
} else {
    var search = document.getElementById("filter");
    var states = document.getElementById("state-filter");
    // a list's search is kept for this tab, in the browser only; a form's
    // search ([data-forget], the group form's members) starts empty
    var remember = !search.hasAttribute("data-forget");
    var key = document.title + "_filter";
    function keep(value, which) {
        try {
            if (value) {
                sessionStorage.setItem(which || key, value);
            } else {
                sessionStorage.removeItem(which || key);
            }
        } catch (e) {
            // storage turned off: the search is not kept
        }
    }
    try {
        search.value = remember && sessionStorage.getItem(key) || "";
    } catch (e) {
        search.value = "";
    }
    search.addEventListener("input", function () {
        if (remember) {
            keep(search.value);
        }
        filterTable(document);
    });
    if (states) {
        states.addEventListener("change", function () {
            filterTable(document);
        });
    }
    // a row of pills (data-pill="value"): the one pressed sets its filter (a hidden
    // input) and is remembered under which, as the search is; the value kept is chosen
    // again, or forgotten when no pill has it any longer (a tag made again later is
    // not chosen by itself). Gives the function that chooses a value's pill.
    function pillRow(pills, input, which) {
        var all = pills.querySelectorAll("[data-pill]");
        function choose(pill) {
            // one behind "…" (kept, or chosen by a badge): the pills behind it show
            var others = pill.parentElement.closest("[hidden]");
            if (others) {
                others.hidden = false;
                others.previousElementSibling.hidden = true;
            }
            input.value = pill.dataset.pill;
            keep(input.value, which);
            all.forEach(function (other) {
                other.classList.toggle("active", other === pill);
                other.setAttribute("aria-pressed", other === pill);
            });
            filterTable(document);
        }
        function chooseValue(value) {
            var pill = Array.prototype.find.call(all, function (one) { return one.dataset.pill === value; });
            if (pill) {
                choose(pill);
            }
            return pill;
        }
        pills.addEventListener("click", function (event) {
            var pill = event.target.closest("[data-pill]");
            if (pill) {
                choose(pill);
            }
        });
        var kept = "";
        try {
            kept = sessionStorage.getItem(which) || "";
        } catch (e) {
            // storage turned off: all
        }
        if (kept && !chooseValue(kept)) {
            keep("", which);
        }
        return chooseValue;
    }
    var statePills = document.getElementById("state-pills");
    var chooseState = statePills && pillRow(statePills, states, key + "_state");
    var tagPills = document.getElementById("tag-pills");
    var chooseTag = tagPills && pillRow(tagPills, document.getElementById("tag-filter"), key + "_tag");
    if (!tagPills) {
        keep("", key + "_tag");  // no row has a tag: none is kept to come back later
    }
    // a link may ask for one tag's rows (the Tags page: ?tag=name): only that tag then, on a
    // list that has it. The address loses it, so the list's own reload keeps what is chosen afterwards.
    var query = new URLSearchParams(window.location.search);
    if (query.has("tag") && chooseTag && chooseTag(query.get("tag"))) {
        search.value = "";
        keep("");
        if (chooseState) {
            chooseState("");
        }
        filterTable(document);
        query.delete("tag");
        history.replaceState(null, "", window.location.pathname + (query.size ? "?" + query : "") + window.location.hash);
    }
    document.addEventListener("click", function (event) {
        var more = event.target.closest("[data-show-tags]");
        if (more) {
            var others = more.nextElementSibling;
            more.hidden = true;
            others.hidden = false;
            // the focus is not lost with the button: the first tag shown takes it, or the tags if they are not buttons
            (others.querySelector("button:not([hidden])") || others).focus();
            return;
        }
        var badge = event.target.closest("[data-tag-filter]");
        if (badge && chooseTag) {
            chooseTag(badge.dataset.tagFilter);
        }
    });
    // the VMs with notifications (instance_name_cell.html): shown while the list has any
    const noticed = document.getElementById("noticed");
    function toggleNoticed(active) {
        noticed.setAttribute("aria-pressed", String(active));
        noticed.classList.toggle("active", active);
        filterTable(document);
    }
    if (noticed) {
        const many = document.querySelectorAll("[data-noticed]").length;
        noticed.hidden = !many;
        noticed.querySelector(".badge").textContent = many;
        noticed.addEventListener("click", function () {
            toggleNoticed(noticed.getAttribute("aria-pressed") !== "true");
        });
        // the page of what needs attention asks for them
        if (many && query.has("noticed")) {
            toggleNoticed(true);
        }
    }
    const restart = document.getElementById("restart-filter");
    if (restart) {
        // the cluster's Availability asks for those that are not ready
        if ([...restart.options].some(option => option.value === query.get("restart"))) restart.value = query.get("restart");
        restart.addEventListener("change", () => filterTable(document));
    }
    const power = document.getElementById("power-filter");
    power?.addEventListener("change", () => filterTable(document));
    const favorites = document.getElementById("favorites");
    // what is chosen behind the Filter button, beside it
    const filters = document.getElementById("list-filters");
    if (filters) {
        const chips = document.querySelector("[data-chips]"), on = filters.querySelector("[data-filters-on]");
        document.addEventListener("panel-filter", () => {
            const chosen = [restart, power].filter(select => select?.value).map(select => [select.selectedOptions[0].text, () => { select.value = ""; }]);
            if (favorites?.getAttribute("aria-pressed") === "true") chosen.push([favorites.textContent.trim(), () => toggleFavorites(false)]);
            on.hidden = !chosen.length;
            on.textContent = chosen.length;
            chips.replaceChildren(...chosen.map(([name, undo]) => {
                const chip = document.createElement("button");
                chip.type = "button";
                chip.className = "btn btn-sm btn-outline-secondary";
                chip.textContent = name + " ×";
                chip.setAttribute("aria-label", chips.dataset.remove.replace("%(name)s", name));
                chip.addEventListener("click", () => { undo(); filterTable(document); filters.querySelector("button").focus(); });
                return chip;
            }));
        });
    }
    function toggleFavorites(active) {
        favorites.setAttribute("aria-pressed", String(active));
        favorites.classList.toggle("active", active);
    }
    if (favorites) {
        favorites.hidden = false;
        favorites.addEventListener("click", function () {
            toggleFavorites(favorites.getAttribute("aria-pressed") !== "true");
            filterTable(document);
        });
        document.querySelectorAll("[data-favorite]").forEach(function (star) {
            const storageKey = "molnheim.favorite." + favorites.dataset.user + "." + star.dataset.favorite;
            function paint(active) {
                star.setAttribute("aria-pressed", String(active));
                star.closest("tr").dataset.starred = String(active);
                star.firstElementChild.className = active ? "bi bi-star-fill" : "bi bi-star";
            }
            star.hidden = false;
            try { paint(localStorage.getItem(storageKey) === "1"); } catch {}
            star.addEventListener("click", function () {
                const active = star.getAttribute("aria-pressed") !== "true";
                paint(active);
                try {
                    if (active) localStorage.setItem(storageKey, "1");
                    else localStorage.removeItem(storageKey);
                } catch {}
                filterTable(document);
            });
        });
    }
    var clear = document.getElementById("clear-filters");
    if (clear) {
        clear.addEventListener("click", function () {
            search.value = "";
            if (favorites) toggleFavorites(false);
            if (noticed) toggleNoticed(false);
            if (restart) restart.value = "";
            if (power) power.value = "";
            keep("");
            if (chooseTag) {
                chooseTag("");
            }
            if (chooseState) {
                chooseState("");
            } else if (states) {
                states.value = "";
            }
            filterTable(document);
            search.focus();  // the button hid with the message it is in
        });
    }
    filterTable(document);
}
