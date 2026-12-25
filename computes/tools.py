"""The programs a host needs for what the panel reads of its hardware: which are there, and what is left out without them."""
from datetime import timedelta

from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop

from .models import Compute

# part of the hardware probe (computes.hardware)
READ = """
echo @tools
for t in sensors ipmitool ipmiutil smartctl ethtool zypper dnf apt-get; do command -v $t >/dev/null && echo "has $t"; done
{ [ -e /dev/ipmi0 ] || [ -d /sys/class/ipmi/ipmi0 ] || [ -d /sys/firmware/dmi/entries/38-0 ]; } && echo "has bmc"
:
"""
KNOWN = ("sensors", "ipmitool", "ipmiutil", "smartctl", "ethtool", "zypper", "dnf", "apt-get", "bmc")
IPMI = ("ipmitool", "ipmiutil")
PACKAGES = {"smartctl": "smartmontools"}
WITHOUT = {
    "ipmi": gettext_noop("The host has a BMC, but neither ipmitool nor ipmiutil. Its sensors, event log and faults are not read, and its address cannot be found."),
    "ipmitool": gettext_noop("Without ipmitool the BMC's event log, chassis faults and firmware are not read."),
    "sensors": gettext_noop("Without sensors (lm_sensors) the temperatures of the processors are not read."),
    "smartctl": gettext_noop("Without smartctl the health of the host's disks is not read."),
    "ethtool": gettext_noop("Without ethtool the temperature of network modules is not read."),
}


def parse(text):
    """The names of KNOWN the host has, or None when it did not tell."""
    _before, mark, rest = text.partition("\n@tools\n")
    if not mark:
        return None
    told = {line[4:] for line in rest.partition("\n@")[0].splitlines() if line.startswith("has ")}
    return [name for name in KNOWN if name in told]


def package(name, has):
    if name == "sensors":
        return "lm-sensors" if "apt-get" in has else "lm_sensors" if "dnf" in has else "sensors"
    return PACKAGES.get(name, name)


def missing(has):
    """[{tool, text}] of what the host does not have, that of the BMC first; [] when it did not tell."""
    if has is None:
        return []
    found = []
    if "bmc" in has:
        if not any(name in has for name in IPMI):
            found.append("ipmi")
        elif "ipmitool" not in has:
            found.append("ipmitool")
    found += [name for name in ("sensors", "smartctl", "ethtool") if name not in has]
    return [{"tool": name, "text": _(WITHOUT[name])} for name in found]


def command(rows, has):
    """What installs the missing ones, where the host's package manager is known."""
    names = " ".join(package("ipmitool" if row["tool"] == "ipmi" else row["tool"], has) for row in rows)
    manager = next((words for name, words in (("zypper", "zypper install"), ("dnf", "dnf install"), ("apt-get", "apt install")) if name in has), None)
    return f"{manager} {names}" if manager and names else ""


def last(host):
    """What the host last told in a week, or None."""
    from instances.models import HostSample

    rows = HostSample.objects.filter(compute=host, at__gte=timezone.now() - timedelta(days=7), hardware__has_key="tools")
    return rows.order_by("-at").values_list("hardware__tools", flat=True).first()


def no_ipmi(host):
    """Whether the host is known to have neither of the tools that ask its BMC."""
    has = last(host) if host.pk else None
    return has is not None and not any(name in has for name in IPMI)


def unread():
    """The hosts with a BMC nothing on them can ask, for the Health page."""
    from .hardware import enabled

    rows = []
    for host in Compute.objects.order_by("name"):
        if enabled(host) and (has := last(host)) and (lost := [row for row in missing(has) if row["tool"] == "ipmi"]):
            rows.append({"host": host, "text": lost[0]["text"], "command": command(lost, has)})
    return rows
