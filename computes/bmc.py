"""The power of a host through its management controller (BMC), over IPMI on the network. The password goes to ipmitool in its environment,
never on its command line."""
import os
import subprocess
import time

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_noop

from vrtManager.util import OperationError

from .validators import validate_login, validate_migration_address

ON, OFF = "on", "off"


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
