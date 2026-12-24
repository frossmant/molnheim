"""Read local sensors over the compute's pinned SSH transport. Never accept remote commands."""
import os
import re
import subprocess

from django.core.exceptions import ValidationError

from computes.validators import validate_hostname, validate_login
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
    names = os.getenv("MOLNHEIM_HARDWARE_HOSTS", "").split(",")
    return host.type == CONN_SSH and any(n.strip() in ("*", host.name) for n in names if n.strip())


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


def parse(text):
    rows = []
    source = chip = ""
    limit = int(os.getenv("MOLNHEIM_TEMPERATURE_THRESHOLD", "85"))
    for line in text.splitlines():
        if len(rows) >= 128:
            break
        if line in ("@sensors", "@ipmitool", "@ipmiutil"):
            source = line[1:]
            continue
        if line == "@summary":
            source = ""
            continue
        if line.startswith("ipmiutil sensor version"):
            source = "ipmiutil"
            continue
        if not source or not line.strip() or len(line) > 512:
            continue
        state = ""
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
            header = re.search(r"(?:sensnum|snum)\s+\w+\s+(.+?)\s*=\s*\w+\s+(\S+)\s+(.+)", line, re.I)
            if not header:
                continue
            label, state, raw = header.groups()
            if state.lower() in ("absent", "notavailable", "disabled"):
                continue
            alarm = state.lower() not in ("ok", "normal")
            match = READING.match(raw)
        if not match:
            continue
        value = float(match[1])
        unit = UNITS[match[2].lower()]
        if unit == "°C":
            high = min(limit, high) if high is not None else limit
        if high is not None and value >= high:
            alarm = True
        name = "".join(c for c in label[:96] if c.isprintable())
        status = "Normal"
        if alarm:
            status = state if state.lower() not in ("", "ok", "normal") and re.fullmatch(r"[a-zA-Z_-]{1,24}", state) else "Warning"
        rows.append({"status": status, "source": source, "name": name, "value": value, "unit": unit, "high": high, "alarm": alarm})
    return rows


def probe(host, script, timeout):
    if not enabled(host):
        return "", "SSH monitoring disabled"
    args = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=3", "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes"]
    try:
        validate_hostname(host.hostname)
        validate_login(host.login)
        if host.login:
            args += ["-l", host.login]
        result = subprocess.run([*args, "--", host.hostname, "sh", "-s"], input=script.encode(),
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.SubprocessError, ValidationError):
        return "", "SSH probe unavailable or timed out"
    if result.returncode:
        return "", "SSH probe failed. Check host trust and login."
    return result.stdout.decode("utf-8", errors="replace"), ""


def collect(host):
    if not enabled(host):
        return {}
    from computes import writeback

    text, error = probe(host, writeback.READ + REMOTE, timeout=24)
    if error:
        return {"error": error}
    rows = parse(text)
    info = controller(text)
    data = {"readings": rows, "controller": info, "faults": faults(info), "writeback": writeback.parse(text)}
    if not rows:
        data["error"] = "No numeric readings. Check tools, timeout and sensor permissions."
    return data
