"""Read local sensors over the compute's pinned SSH transport. Never accept remote commands."""
import os
import re
import subprocess
import time
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.utils import timezone

from computes import health, tools
from computes.remote import ssh
from vrtManager.connection import CONN_SSH

TUNED = """if command -v tuned-adm >/dev/null; then
    timeout 2 tuned-adm active 2>/dev/null | head -c 256
fi
"""


def active_profile(text):
    match = re.search(r"^Current active profile:[ \t]*([A-Za-z0-9._+/-]{1,80}(?: [A-Za-z0-9._+/-]{1,80}){0,3})[ \t]*$", text, re.M)
    return match[1] if match else ""


REMOTE = "export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin\n" + TUNED + r"""
if command -v sensors >/dev/null; then
    echo @sensors
    timeout 2 sensors 2>/dev/null | head -c 32768
fi
if command -v ethtool >/dev/null; then
    echo @modules
    timeout 3 sh -c 'for d in /sys/class/net/*/device; do
        [ -e "$d/physfn" ] && continue
        n=${d%/device}; n=${n##*/}
        t=$(ethtool -m "$n" 2>/dev/null | grep -E "^[[:space:]]*Module temperature( high warning threshold)? *:") || continue
        printf "%s\n" "== $n" "$t"
    done' 2>/dev/null | head -c 8192
fi
ipmi=""
if command -v ipmiutil >/dev/null; then
    ipmi=$(timeout 4 ipmiutil sensor 2>/dev/null | head -c 65536)
    echo @ipmiutil
    printf '%s\n' "$ipmi"
    echo @summary
    timeout 2 ipmiutil lan 2>/dev/null | grep -E '^(SuperMicro Lan Interface|SOL Enable|Lan Param[(]4[)] IP addr src)' | head -c 512
fi
if command -v ipmitool >/dev/null && ! printf '%s\n' "$ipmi" | grep -q "SDR Full"; then
    echo @ipmitool
    timeout 4 ipmitool sdr 2>/dev/null | head -c 65536
fi
if command -v ipmitool >/dev/null; then
    echo @summary
    timeout 2 ipmitool sel info 2>/dev/null | grep -E '^(Entries|Percent Used|Overflow) ' | head -c 256
    timeout 2 ipmitool fru print 0 2>/dev/null | grep -E '^ *Board (Mfg |Area Checksum)' | head -c 256
    timeout 2 ipmitool chassis status 2>/dev/null | grep -E '^(System Power |Power Overload |Power Fault |Cooling/Fan Fault |Chassis Intrusion )' | head -c 512
    timeout 2 ipmitool mc info 2>/dev/null | head -c 8192
fi
"""
NUMBER = r"[-+]?\d{1,6}(?:\.\d{1,6})?"
READING = re.compile(rf"({NUMBER})\s*(degrees C|°?C\b|RPM|Volts|Watts|Amps|V\b|W\b|A\b)", re.I)
UNITS = {"c": "°C", "°c": "°C", "degrees c": "°C", "rpm": "RPM", "volts": "V",
         "watts": "W", "amps": "A", "v": "V", "w": "W", "a": "A"}


def enabled(host):
    return host.type == CONN_SSH and host.watch_hardware


def controller(text):
    """Only keep bounded status fields. Discard addresses, accounts and access settings."""
    fields = {}
    if profile := active_profile(text):
        fields["TuneD"] = profile
    patterns = {
        "BMC firmware": r"-- BMC version ([\d.]{1,15})",
        "IPMI": r"IPMI version ([\d.]{1,15})",
        "Power-on hours": r"Power On Hours\s*=\s*(\d{1,10}) hours",
        "LAN mode": r"SuperMicro Lan Interface\s*:\s*\w+\s*:\s*(Failover|Dedicated|Shared)",
        "Address mode": r"IP addr src:\s*\w+\s*:\s*(Static|DHCP)",
        "Serial over LAN": r"SOL Enable:\s*\w+\s*:\s*(enabled|disabled)",
    }
    for name, pattern in patterns.items():
        if match := re.search(pattern, text, re.I):
            fields[name] = match[1]
    capabilities = []
    in_support = False
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            in_support = key.strip() == "Additional Device Support"
        elif in_support and line.strip() in CAPABILITIES:
            capabilities.append(line.strip())
        if key.strip() == "Aux Firmware Rev Info":
            in_support = False
        rule = INVENTORY.get(key.strip())
        if rule and re.fullmatch(rule[1], value.strip(), re.I):
            fields[rule[0]] = value.strip()
    if capabilities:
        fields["Capabilities"] = ", ".join(dict.fromkeys(capabilities))
    return fields


CAPABILITIES = {
    "Sensor Device", "SDR Repository Device", "SEL Device", "FRU Inventory Device",
    "IPMB Event Receiver", "IPMB Event Generator", "Bridge", "Chassis Device",
}

INVENTORY = {
    "Device ID": ("Device ID", r"\d{1,5}"),
    "Device Revision": ("Device revision", r"\d{1,5}"),
    "Manufacturer ID": ("Manufacturer ID", r"\d{1,10}"),
    "Manufacturer Name": ("Manufacturer", r"[A-Za-z0-9 .&_-]{1,64}"),
    "Product ID": ("Product ID", r"\d{1,6}(?: \(0x[0-9a-f]{1,8}\))?"),
    "Product Name": ("Model", r"[A-Za-z0-9 .+/_()-]{1,64}"),
    "Device Available": ("BMC available", r"yes|no"),
    "Provides Device SDRs": ("Device SDRs", r"yes|no"),
    "Board Mfg": ("Board manufacturer", r"[A-Za-z0-9 .&_-]{1,48}"),
    "Board Area Checksum": ("Board checksum", r"OK|Bad|Invalid"),
    "Entries": ("SEL entries", r"\d{1,8}"),
    "Percent Used": ("SEL usage", r"\d{1,3}%"),
    "Overflow": ("SEL overflow", r"true|false"),
    "Firmware Revision": ("BMC firmware", r"[\d.]{1,15}"),
    "IPMI Version": ("IPMI", r"[\d.]{1,15}"),
    "System Power": ("System power", r"on|off"),
    "Power Overload": ("Power overload", r"true|false"),
    "Power Fault": ("Power fault", r"true|false"),
    "Cooling/Fan Fault": ("Cooling fault", r"true|false"),
    "Chassis Intrusion": ("Chassis intrusion", r"active|inactive"),
}


def faults(info):
    result = [name for name in ("SEL overflow", "Power overload", "Power fault", "Cooling fault", "Chassis intrusion")
              if info.get(name, "").lower() in ("true", "active")]
    if int(info.get("SEL usage", "0%").rstrip("%")) >= 90:
        result.append("SEL nearly full")
    if info.get("BMC available", "yes").lower() == "no":
        result.append("BMC reports device unavailable")
    if info.get("Board checksum", "OK").lower() != "ok":
        result.append("Board checksum failure")
    return result


def modules(text):
    """[(interface, °C, the module's own limit or None)] of the network modules (SFP+, QSFP) that measure themselves."""
    found = []
    for part in text.split("\n== ")[1:]:
        name = part.partition("\n")[0].strip()
        now = re.search(rf"^\s*Module temperature\s*:\s*({NUMBER}) degrees C", part, re.M)
        high = re.search(rf"^\s*Module temperature high warning threshold\s*:\s*({NUMBER}) degrees C", part, re.M)
        if now and re.fullmatch(r"[\w.@:-]{1,15}", name):
            found.append((name, float(now[1]), float(high[1]) if high and float(high[1]) > 0 else None))
    return found


def network_ports(host):
    """({interface: the reading of its network module}, {interface: its errors}) of the host's last sample, when that is recent."""
    from instances.models import HostSample

    if not enabled(host):
        return {}, {}
    sample = HostSample.objects.filter(compute=host, at__gte=timezone.now() - timedelta(minutes=15)).order_by("-at").first()
    told = sample.hardware if sample else {}
    return ({r["interface"]: r for r in told.get("readings", []) if r.get("interface") and r["value"] is not None},
            {row["name"]: row for row in told.get("ports", [])})


def parse(text):
    rows = []
    source = chip = ""
    limit = int(os.getenv("MOLNHEIM_TEMPERATURE_THRESHOLD", "85"))
    section = re.search(r"^@modules$(.*?)(?=^@|\Z)", text, re.M | re.S)
    for name, value, high in modules(section[1]) if section else []:
        high = min(limit, high) if high is not None else limit
        alarm = value >= high
        rows.append({"status": "Warning" if alarm else "Normal", "source": "ethtool", "name": f"{name} · Network module", "interface": name,
                     "value": value, "unit": "°C", "high": high, "alarm": alarm})
    for line in text.splitlines():
        if len(rows) >= 128:
            break
        if line in ("@sensors", "@ipmitool", "@ipmiutil"):
            source = line[1:]
            continue
        if line.startswith("@"):
            source = ""
            continue
        if line.startswith("ipmiutil sensor version"):
            source = "ipmiutil"
            continue
        if not source or not line.strip() or len(line) > 512:
            continue
        state = raw_hex = ""
        alarm = False
        high = None
        if source == "sensors":
            if ":" not in line:
                if not line[0].isspace():
                    chip = line.strip()[:48]
                continue
            label, raw = line.split(":", 1)
            label = f"{chip} · {label.strip()}"
            match = READING.match(raw.strip())
            alarm = "ALARM" in raw
            highs = re.findall(rf"(?:high|crit|max)\s*=\s*({NUMBER})", raw)
            high = min(map(float, highs), default=None)
        elif source == "ipmitool":
            parts = [p.strip() for p in line.split("|")]
            if len(parts) == 3:
                label, raw, status = parts
                match = READING.fullmatch(raw)
            elif len(parts) >= 4:
                label, value, unit, status = parts[:4]
                match = READING.fullmatch(value + " " + unit)
            else:
                continue
            alarm = status.lower() in {"nc", "cr", "nr", "lnc", "lcr", "lnr", "unc", "ucr", "unr"}
            state = status if alarm else ""
            high = min((float(v) for v in parts[7:10] if re.fullmatch(NUMBER, v)), default=None)
        else:
            header = re.search(r"(?:sensnum|snum)\s+\w+\s+(.+?)\s*=\s*(\w+)\s+(\S+)\s+(.+)", line, re.I)
            if not header:
                continue
            label, raw_hex, state, raw = header.groups()
            if state.lower() in ("absent", "notavailable", "disabled"):
                continue
            alarm = state.lower() not in ("ok", "normal")
            match = READING.match(raw)
        if not match:
            continue
        told = alarm  # by the tool itself, whatever limit is set here
        value = float(match[1])
        unit = UNITS[match[2].lower()]
        # a BMC lists a sensor its board does not have, and tells 0 °C of it: nothing measured, and no alarm
        dead = source != "sensors" and unit == "°C" and value == 0 and not raw_hex.strip("0")
        if unit == "°C":
            high = min(limit, high) if high is not None else limit
        if high is not None and value >= high:
            alarm = True
        name = "".join(c for c in label[:96] if c.isprintable())
        status = "Normal"
        if alarm:
            status = state if state.lower() not in ("", "ok", "normal") and re.fullmatch(r"[a-zA-Z_-]{1,24}", state) else "Warning"
        if dead:
            value, high, alarm, status = None, None, False, "No reading"
        rows.append({"status": status, "source": source, "name": name, "value": value, "unit": unit, "high": high, "alarm": alarm,
                     **({"told": True} if told and not dead else {})})
    return rows


# when the QEMU of each VM started: its file with the process number is written then
VMS = r"""
echo @vms
for p in /run/libvirt/qemu/*.pid; do
    [ -f "$p" ] || continue
    n=${p##*/}; echo "vm $(stat -c %Y "$p") ${n%.pid}"
done 2>/dev/null | head -c 65536
"""
DISKS = 3300  # seconds between two readings of the disks


def key_of(row):
    """What a sensor's own limit is kept under: the cores of a processor share one."""
    return row["source"] + "|" + CORE.sub(r"\1 · Cores", row["name"])


CORE = re.compile(r"^(.*) · Core (\d+)$")


def limited(rows, limits):
    """The readings with the limits an administrator set, in place of the sensors' own and the panel's; a fan's is the least it may turn."""
    for row in rows:
        if row["unit"] == "RPM" and (least := (limits or {}).get(key_of(row))) is not None:
            slow = row["value"] < least
            row.update(least=least, own=True, alarm=row["alarm"] or slow, status="Warning" if slow and not row["alarm"] else row["status"])
            continue
        high = (limits or {}).get(key_of(row)) if row["unit"] == "°C" and row["value"] is not None else None
        if high is not None:
            alarm = row.get("told", False) or row["value"] >= high
            row.update(high=high, alarm=alarm, own=True, status=(row["status"] if row["alarm"] else "Warning") if alarm else "Normal")
    return rows


def kept(host):
    """What the last answer of the host told, to compare with; {} without one of the last week."""
    from instances.models import HostSample

    rows = HostSample.objects.filter(compute=host, at__gte=timezone.now() - timedelta(days=7), hardware__has_key="ports")
    return rows.order_by("-at").values_list("hardware", flat=True).first() or {}


def probe(host, script, timeout):
    if not enabled(host):
        return "", "SSH monitoring disabled"
    try:
        result = subprocess.run(ssh(host), input=script.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.SubprocessError, ValidationError):
        return "", "SSH probe unavailable or timed out"
    if result.returncode:
        return "", "SSH probe failed. Check host trust and login."
    return result.stdout.decode("utf-8", errors="replace"), ""


def collect(host):
    if not enabled(host):
        return {}
    from computes import writeback

    before, now = kept(host), time.time()
    # the disks once an hour: what they tell changes slowly
    ask = now - before.get("disks_at", 0) > DISKS
    script = health.STARTED + writeback.READ + REMOTE + tools.READ + health.PORTS + health.ARRAYS + VMS + health.CLOCK + health.ENDED + (health.SMART if ask else "")
    text, error = probe(host, script, timeout=36 if ask else 29)
    ended = time.time()
    if error:
        return {"error": error}
    text, _, smart = text.partition("\n@smart\n")
    rows = limited(parse(text), host.sensor_limits)
    info = controller(text)
    data = {"readings": rows, "controller": info, "faults": faults(info), "writeback": writeback.parse(text)}
    if smart:
        data.update(disks=health.disks(smart, before.get("disks", ())), disks_at=int(now))
    elif "disks" in before and now - before["disks_at"] < 86400:
        data.update(disks=before["disks"], disks_at=before["disks_at"])
    if "\n@ports\n" in text:
        data["ports"] = health.ports(text, before.get("ports", ()), now)
    if (has := tools.parse(text)) is not None:
        data["tools"] = has
    if "\n@arrays\n" in text:
        data["arrays"] = health.arrays(text)
    data["started"] = {name: int(at) for at, name in re.findall(r"^vm (\d{9,12}) (.{1,255})$", text, re.M)[:1000]}
    if clock := health.clock(text, now, ended, before.get("clock")):
        data["clock"] = clock
    data["problems"] = health.problems(data, now)
    if not rows:
        data["error"] = "No numeric readings. Check tools, timeout and sensor permissions."
    return data
