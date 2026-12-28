"""Read-only host checks for administrators."""
import subprocess
from datetime import timedelta

from django.utils import timezone
from django.utils.translation import gettext as _
from django.core.exceptions import ValidationError

from .ssh import identity as identity
from .validators import validate_hostname, validate_login


def record_success(host):
    now = timezone.now()
    if host.pk and (not host.last_connected or now - host.last_connected >= timedelta(minutes=1)):
        from .models import Compute
        Compute.objects.filter(pk=host.pk, hostname=host.hostname, login=host.login, type=host.type).update(last_connected=now)
        host.last_connected = now


def hint(error):
    text = str(error).lower()
    if "permission denied" in text or "authentication" in text:
        return _("Check the SSH login, authorized key and libvirt permissions.")
    if "host key" in text:
        return _("Verify the host fingerprint and review known_hosts.")
    if "refused" in text:
        return _("Check the listening service and firewall on the host.")
    if "resolve" in text or "name or service" in text:
        return _("Check the host name and container DNS settings.")
    return _("Check host reachability and the libvirt service.")


def ssh_args(host):
    """The noninteractive ssh to a configured compute, without a command."""
    validate_hostname(host.hostname)
    validate_login(host.login)
    return ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=5", *(["-l", host.login] if host.login else []), host.hostname]


def system_info(host):
    """One bounded, noninteractive SSH request to a configured compute."""
    try:
        result = subprocess.run([*ssh_args(host), "uname -r && cat /proc/uptime && ip -brief address"],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=9)
        if result.returncode:
            return {"error": hint(result.stderr)}
        kernel, uptime, interfaces = result.stdout.split("\n", 2)
        return {"kernel": kernel, "uptime": timedelta(seconds=int(float(uptime.split()[0]))),
                "interfaces": interfaces.strip()}
    except (ValidationError, OSError, ValueError, IndexError, OverflowError, subprocess.TimeoutExpired):
        return {"error": _("Could not read the kernel, uptime or network interfaces over SSH.")}
