"""The power of a host through its management controller (BMC), over IPMI on the network. The password goes to ipmitool in its environment,
never on its command line."""
import ipaddress
import logging
import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from django.core.exceptions import ValidationError
from django.db import connections
from django.utils.translation import gettext_noop

from operations.alerts import alert
from operations.utils import said, say
from vrtManager.util import OperationError

from .remote import ssh
from .validators import validate_login, validate_migration_address

logger = logging.getLogger(__name__)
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


# -- whether it would work when it is needed ---------------------------------

EVERY = 1800  # seconds between two looks
_running = None


def trouble(host):
    """Why the panel could not switch the host off when it is lost, as a message, or [] when it could. As last asked."""
    if not known(host):
        return say(gettext_noop("%(host)s has no BMC address"), host=host.name)
    if type(host).objects.filter(bmc_address=host.bmc_address).exclude(pk=host.pk).exists():
        return say(gettext_noop("%(host)s has the BMC address of another host"), host=host.name)
    seen = host.bmc_seen
    return seen.get("error", []) if seen.get("address") == host.bmc_address else []


def failing():
    """The hosts whose BMC is written down but would not do, each with why (bmc_why)."""
    from .models import Compute

    rows = []
    for host in Compute.objects.exclude(bmc_address="").order_by("name"):
        if why := trouble(host):
            host.bmc_why = why
            rows.append(host)
    return rows


def look(host):
    """Asks the BMC for the power, and keeps and tells what is wrong with that."""
    try:
        state(host)
    except OperationError as error:
        why = said(error)
    else:
        why = []
    before = host.bmc_seen if host.bmc_seen.get("address") == host.bmc_address else {}
    host.bmc_seen = {"at": time.time(), "address": host.bmc_address, "error": why}
    type(host).objects.filter(pk=host.pk).update(bmc_seen=host.bmc_seen)
    if bool(why) != bool(before.get("error")):
        alert(say(gettext_noop("BMC of %(host)s"), host=host.name), why or say(gettext_noop("The BMC answers again.")), event="host.bmc", resolved=not why,
              compute=host, path=f"/computes/{host.pk}/")


def run():
    """The worker's periodic task, in a thread of its own: a BMC that does not answer takes its time."""
    global _running
    from .models import Compute

    if _running and _running.is_alive():
        return
    now = time.time()
    due = [host for host in Compute.objects.exclude(bmc_address="") if host.bmc_seen.get("address") != host.bmc_address or now - host.bmc_seen.get("at", 0) > EVERY]
    if not due:
        return

    def one(host):
        try:
            look(host)
        except Exception:
            logger.exception("the BMC of %s could not be looked at", host.name)
        finally:
            connections.close_all()

    def work():
        with ThreadPoolExecutor(4, "bmc") as pool:
            list(pool.map(one, due))

    _running = threading.Thread(target=work, name="bmc", daemon=True)
    _running.start()
