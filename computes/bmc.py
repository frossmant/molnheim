"""The power of a host through its management controller (BMC), over IPMI on the network. The password goes to ipmitool in its environment,
never on its command line."""
import ipaddress
import os
import re
import subprocess
import time

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_noop

from vrtManager.util import OperationError

from .remote import ssh
from .validators import validate_login, validate_migration_address

ON, OFF = "on", "off"
# asks the BMC from its own host, which takes no login; both tools only read here
FIND = b"""PATH=$PATH:/usr/sbin:/sbin
[ "$(id -u)" = 0 ] && sudo= || sudo="sudo -n"
command -v ipmitool >/dev/null || command -v ipmiutil >/dev/null || { echo @none; exit 0; }
if command -v ipmitool >/dev/null; then
    echo @ipmitool
    timeout 8 $sudo ipmitool lan print 2>/dev/null | head -c 8192
    timeout 8 $sudo ipmitool user list 1 2>/dev/null | head -c 4096
fi
if command -v ipmiutil >/dev/null; then
    echo @ipmiutil
    timeout 10 $sudo ipmiutil lan 2>/dev/null | grep -E '^(Lan Param[(][34][)]|User Access)' | head -c 8192
fi
exit 0
"""


def known(host):
    return bool(host.bmc_address)


def _run(host, *words):
    try:
        validate_migration_address(host.bmc_address)
        validate_login(host.bmc_login)
    except ValidationError as error:
        raise OperationError(gettext_noop("The BMC of %(host)s has no valid address or login"), host=host.name) from error
    command = ["ipmitool", "-I", "lanplus", "-H", host.bmc_address, "-U", host.bmc_login or "ADMIN", "-E", "-N", "2", "-R", "2", "chassis", "power", *words]
    try:
        done = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
                              env={"PATH": os.environ.get("PATH", os.defpath), "HOME": "/nonexistent", "LC_ALL": "C", "IPMI_PASSWORD": host.bmc_password})
    except FileNotFoundError as error:
        raise OperationError(gettext_noop("The panel has no ipmitool to ask a BMC with")) from error
    except (OSError, subprocess.SubprocessError) as error:
        raise OperationError(gettext_noop("The BMC of %(host)s does not answer"), host=host.name) from error
    if done.returncode:
        raise OperationError(gettext_noop("The BMC of %(host)s does not answer, or refuses the login"), host=host.name)
    return done.stdout.decode("utf-8", "replace").strip()


def state(host):
    """Whether the host is switched ON or OFF, as its BMC says; raises OperationError when it does not say."""
    said = _run(host, "status").lower()
    if said == "chassis power is on":
        return ON
    if said == "chassis power is off":
        return OFF
    raise OperationError(gettext_noop("The BMC of %(host)s gave an answer that is not understood"), host=host.name)


def ask_off(host):
    """Has the host's operating system shut down, as a short press of the power button does."""
    _run(host, "soft")


def switch(host, wanted, wait=30):
    """Switches the host's power, at once, and waits until its BMC says that it is so."""
    if state(host) != wanted:
        _run(host, wanted)
    until = time.monotonic() + wait
    while state(host) != wanted:
        if time.monotonic() > until:
            raise OperationError(gettext_noop("The BMC of %(host)s was told, but its power did not change"), host=host.name)
        time.sleep(1)


def told(text):
    """(address or None, whether it comes from DHCP, the names of the BMC's users that may switch the power) from what FIND printed."""
    address, dhcp, names = None, False, []
    for line in text.splitlines():
        if found := re.match(r"IP Address\s+: ([0-9.]+)\s*$", line) or re.match(r"Lan Param\(3\) IP address: (\d+[ .]\d+[ .]\d+[ .]\d+)\s*$", line):
            try:
                one = ipaddress.IPv4Address(found[1].replace(" ", "."))
            except ValueError:
                continue
            if address is None and not one.is_unspecified:
                address = str(one)
        elif re.match(r"IP Address Source\s+: DHCP|Lan Param\(4\) IP addr src: .*DHCP", line):
            dhcp = True
        elif found := re.match(r"\d+\s+(\S.*?)\s+(?:true|false)\s+(?:true|false)\s+true\s+(?:ADMINISTRATOR|OPERATOR)\s*$", line) or re.match(
                r"User Access\(chan\d+,user\d+\).*IPMI, (?:Admin|Oper\w*)\s+\(([^)]+)\)", line):
            if found[1] not in names:
                names.append(found[1])
    return address, dhcp, names


def find(host):
    """told() of the host's own BMC, asked over SSH."""
    try:
        done = subprocess.run(ssh(host), input=FIND, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=45)
    except ValidationError as error:
        raise OperationError(gettext_noop("Write the host's address and login first.")) from error
    except (OSError, subprocess.SubprocessError) as error:
        raise OperationError(gettext_noop("The host does not answer over SSH.")) from error
    if done.returncode:
        raise OperationError(gettext_noop("The host does not let the panel in over SSH. Use Test SSH connection first."))
    text = done.stdout.decode("utf-8", "replace")
    if "@none" in text:
        raise OperationError(gettext_noop("The host has neither ipmitool nor ipmiutil. Install one of them, or write the address yourself."))
    address, dhcp, names = told(text)
    if address is None:
        raise OperationError(gettext_noop("The host's BMC told no address: the host has none, the BMC has no network address yet, or the SSH user may not ask it (root, or sudo)."))
    return address, dhcp, names
