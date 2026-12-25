"""What a host's own commands tell of its disks, network ports and clock (computes.hardware sends them), and what is wrong with them."""
import json
import re
import time

HOUR = 3600
ERRORS = 10  # new ones between two readings that are told
DRIFT = 3  # seconds a clock may differ from the panel's
SETTLE = 600  # a clock that differs is told after this long: a host that just started sets it first

# physical ports: no bridge, tap or virtual function has a device of its own that is no function of another
PORTS = r"""
echo @ports
for d in /sys/class/net/*/device; do
    [ -e "$d" ] && [ ! -e "$d/physfn" ] || continue
    n=${d%/device}; s=$n/statistics
    echo "port ${n##*/} $(cat "$n/operstate") $(cat "$n/carrier_changes") $(cat "$s/rx_errors") $(cat "$s/tx_errors") $(cat "$s/rx_dropped") $(cat "$s/tx_dropped") $(cat "$s/rx_bytes" || echo 0) $(cat "$s/tx_bytes" || echo 0) $(cat "$n/speed" 2>/dev/null || echo -1)"
done 2>/dev/null | head -c 8192
"""
STARTED = "echo started $(date +%s.%N)\n"
# software RAID and ZFS
ARRAYS = r"""
echo @arrays
head -c 8192 /proc/mdstat 2>/dev/null
command -v zpool >/dev/null && timeout 3 zpool list -H -o name,health 2>/dev/null | head -n 32 | sed 's/^/zpool /'
"""
# the last of all but the disks
CLOCK = r"""
echo @clock
command -v timedatectl >/dev/null && timeout 2 timedatectl show -p NTPSynchronized 2>/dev/null
"""
ENDED = "echo ended $(date +%s.%N)\n"
# a disk that sleeps is left asleep (-n standby)
SMART = r"""
if command -v smartctl >/dev/null; then
    echo @smart
    timeout 6 sh -c 'smartctl --scan | while read -r dev opt type rest; do
        case "$type" in ""|scsi|ata) type=auto;; esac
        case "$type" in auto|nvme|sat) echo "@disk $dev";; *) echo "@disk $dev $type";; esac
        smartctl -n standby -j -i -H -A -d "$type" "$dev" </dev/null | tr -d "\n" | head -c 65536
        echo
    done' </dev/null 2>/dev/null | head -c 1048576
fi
"""


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 1 << 63 else None


def disk(name, told):
    """What is kept of a disk smartctl describes: no serial number. None without its health."""
    status, attributes = told.get("smart_status"), {}
    nvme = told.get("nvme_smart_health_information_log")
    if not isinstance(nvme, dict):
        nvme = {}
    table = told.get("ata_smart_attributes")
    for row in table.get("table", []) if isinstance(table, dict) else []:
        raw = row.get("raw") if isinstance(row, dict) else None
        if isinstance(raw, dict):
            attributes[row.get("id")] = (_count(raw.get("value")), _count(row.get("value")), str(row.get("name", "")).lower())
    if not isinstance(status, dict) and not nvme and not attributes:
        return None
    passed = status.get("passed") if isinstance(status, dict) else None
    wear = _count(nvme.get("percentage_used"))
    if wear is None:  # SATA SSDs: what is left, of 100
        left = next((attributes[i][1] for i in (231, 233, 177, 202) if i in attributes and re.search("wear|life", attributes[i][2])), None) if told.get("rotation_rate") == 0 else None
        wear = 100 - left if left is not None and left <= 100 else None
    temperature, hours = told.get("temperature"), told.get("power_on_time")
    model = "".join(c for c in str(told.get("model_name") or told.get("scsi_model_name") or "")[:64] if c.isprintable())
    return {
        "name": name, "model": model, "passed": passed if isinstance(passed, bool) else None, "wear": wear,
        "temperature": _count(temperature.get("current")) if isinstance(temperature, dict) else None,
        "hours": _count(hours.get("hours")) if isinstance(hours, dict) else None,
        "warning": bool(_count(nvme.get("critical_warning"))),
        "spare": _count(nvme.get("available_spare")), "least": _count(nvme.get("available_spare_threshold")),
        "lost": _count(nvme.get("media_errors")), "moved": attributes.get(5, (None,))[0],
        "waiting": attributes.get(197, (None,))[0], "unreadable": attributes.get(198, (None,))[0],
    }


def disks(text, before=()):
    """The disks of smartctl's answers. One that sleeps, or did not answer, is as it was before."""
    before, found = {row["name"]: row for row in before}, []
    for part in re.split(r"^@disk ", text, flags=re.M)[1:33]:
        name, _, answer = part.partition("\n")
        name = name.strip()
        if not re.fullmatch(r"/dev/[\w/.:-]{1,40}( [\w,+]{1,24})?", name):
            continue
        try:
            told = json.loads(answer.strip())
        except ValueError:
            told = None
        row = disk(name, told) if isinstance(told, dict) else None
        row = row or before.get(name)
        if row and name not in [kept["name"] for kept in found]:
            found.append(row)
    return found


def ports(text, before=(), now=None):
    """The physical network ports, and what changed since the reading before."""
    now, before, found = int(now or time.time()), {row["name"]: row for row in before}, []
    for line in re.findall(r"^port (.+)$", text, re.M)[:64]:
        match = re.fullmatch(r"([\w.@:-]{1,15}) ([a-z]{1,16}) " + " ".join([r"(\d{1,19})"] * 5) + r"(?: (\d{1,20}) (\d{1,20}) (-?\d{1,9}))?", line.strip())
        if not match:
            continue
        name, state, *numbers, came, went, speed = match.groups()
        changes, received, sent, *dropped = map(int, numbers)
        old = before.get(name, {})
        row = {"name": name, "state": state, "changes": changes, "errors": received + sent, "dropped": sum(dropped),
               "used": state == "up" or old.get("used", False)}
        if came:
            row.update(bytes=int(came) + int(went), speed=int(speed) if int(speed) > 0 else None)
        for key, total, least in (("new", row["errors"] - old.get("errors", row["errors"]), ERRORS), ("lost", changes - old.get("changes", changes), 2)):
            # after a restart of the host both count from nothing
            if total >= least and state == "up":
                row[key], row[f"{key}_at"] = total, now
            elif key in old and now - old[f"{key}_at"] < HOUR:
                row[key], row[f"{key}_at"] = old[key], old[f"{key}_at"]
        found.append(row)
    return found


def arrays(text):
    """The host's disk arrays: {name, kind, state, all, missing} of each md array and ZFS pool."""
    section = re.search(r"^@arrays$(.*?)(?=^@|\Z)", text, re.M | re.S)
    found = []
    for name, state, rest in re.findall(r"^(md[\w-]{1,32}) : (active|inactive)(.*?)(?=^md|^zpool|^unused|\Z)", section[1] if section else "", re.M | re.S):
        if "external:" in rest and not re.search(r"\[\d+/\d+\]", rest):  # the container of a firmware RAID holds arrays and is none
            continue
        count = re.search(r"\[(\d+)/(\d+)\]", rest)
        disks, working = (int(count[1]), int(count[2])) if count else (None, None)
        kind = re.search(r"\b(raid\d+|linear)\b", rest)
        going = re.search(r"(recovery|resync|reshape|check)\s*=\s*([\d.]+)%", rest)
        found.append({"name": name, "kind": kind[1] if kind else "md", "state": state, "all": disks, "missing": max(disks - working, 0) if count else 0,
                      "going": f"{going[1]} {going[2]}%" if going else ""})
    for name, health in re.findall(r"^zpool ([\w.:-]{1,64})\t([A-Z]{1,16})$", section[1] if section else "", re.M):
        found.append({"name": name, "kind": "ZFS", "state": health, "all": None, "missing": 0, "going": ""})
    return found[:64]


def broken(array):
    return bool(array["missing"]) or array["state"] not in ("active", "ONLINE")


def clock(text, began, ended, before=None):
    """How far the host's clock is from the panel's, as the two moments its script told bound it, and whether it is kept in time."""
    first = re.search(r"^started (\d{9,12}(?:\.\d{1,9})?)$", text, re.M)
    last = re.search(r"^ended (\d{9,12}(?:\.\d{1,9})?)$", text, re.M)
    kept = re.search(r"^NTPSynchronized=(yes|no)$", text, re.M)
    if not (first and last):
        return None
    # what it told first was after we began, what it told last before we ended
    most, least = float(first[1]) - began, float(last[1]) - ended
    offset = least if least > 0 else most if most < 0 else 0
    row = {"offset": round(offset, 1), "synced": kept[1] == "yes" if kept else None}
    if abs(offset) > DRIFT or row["synced"] is False:
        row["since"] = (before or {}).get("since", int(ended))
    return row


def problems(data, now=None):
    """[(what, text)] of what is wrong with the disks, the ports and the clock; the alarm of each lasts as long as it is told."""
    found, now = [], now or time.time()
    for row in data.get("disks", []):
        name = f"Disk {row['name']}" + (f" ({row['model']})" if row["model"] else "")
        for key, wrong, text in (
            ("failing", row["passed"] is False or row["warning"], "reports that it is failing"),
            ("worn", (row["wear"] or 0) >= 90, f"has used {row['wear']}% of its life"),
            ("spare", None not in (row["spare"], row["least"]) and row["spare"] <= row["least"], f"has {row['spare']}% spare space left"),
            ("unreadable", bool(row["waiting"] or row["unreadable"] or row["lost"]),
             f"could not read all of its data ({max(row['waiting'] or 0, row['unreadable'] or 0, row['lost'] or 0)} errors)"),
        ):
            if wrong:
                found.append((f"disk {row['name']} {key}", f"{name} {text}"))
    for row in data.get("arrays", []):
        if row["missing"]:
            found.append((f"array {row['name']}", f"Array {row['name']} works without {row['missing']} of its {row['all']} disks"))
        elif broken(row):
            found.append((f"array {row['name']}", f"Array {row['name']} is {row['state']}"))
    for row in data.get("ports", []):
        if row["used"] and row["state"] != "up":
            found.append((f"port {row['name']} link", f"Network port {row['name']} has lost its link"))
        if row.get("new"):
            found.append((f"port {row['name']} errors", f"Network port {row['name']} had {row['new']} new errors"))
        if row.get("lost"):
            found.append((f"port {row['name']} changes", f"Network port {row['name']} lost its link and got it back"))
    row = data.get("clock") or {}
    if "since" in row and now - row["since"] >= SETTLE:
        if abs(row["offset"]) > DRIFT:
            found.append(("clock", f"Its clock is {abs(row['offset'])} seconds {'ahead of' if row['offset'] > 0 else 'behind'} the panel's"))
        else:
            found.append(("clock", "Its clock is not kept in time (NTP)"))
    return found
