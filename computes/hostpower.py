"""Switching off, restarting and switching on a host that is in maintenance and runs no VM. Its operating system shuts down: asked over SSH, or by
its BMC, as with a short press of the power button. Switching it on takes the BMC."""
import subprocess
import time
from datetime import timedelta

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST
from django.views.decorators.debug import sensitive_post_parameters
from django.http import JsonResponse
from libvirt import VIR_CONNECT_LIST_DOMAINS_ACTIVE, libvirtError

from admin.decorators import superuser_only
from molnheim.middleware import error_text
from operations import claims, jobs
from operations.jobs import Kind, Outcome, Plan, register
from operations.models import Claim, Operation
from operations.utils import busy_message, say
from vrtManager.connection import CONN_SSH
from vrtManager.util import OperationError

from . import bmc, lost
from .models import Compute
from .remote import ssh

OFF, ON, RESTART = "off", "on", "restart"
GOES = 600  # seconds a host has to shut down
COMES = 900  # and to start
LOOK = 5
SCRIPT = {word: f'[ "$(id -u)" = 0 ] && sudo= || sudo="sudo -n"\n$sudo systemctl --no-block {command}\n'.encode()
          for word, command in ((OFF, "poweroff"), (RESTART, "reboot"))}


def running(host):
    """The names of the VMs that run on the host; raises libvirtError."""
    return sorted(domain.name() for domain in host.proxy.wvm.listAllDomains(VIR_CONNECT_LIST_DOMAINS_ACTIVE))


def refuse(host, action):
    """Refuses what would stop a VM or act on a host that is not the one shown."""
    if host.read_only:
        raise PermissionDenied
    if action == ON:
        if not bmc.known(host):
            raise OperationError(gettext_noop("The panel can switch a host on only through its BMC"))
        return
    if not host.maintenance:
        raise OperationError(gettext_noop("Put the host in maintenance first"))
    if not host.status:
        raise OperationError(gettext_noop("The panel does not reach the host, so it does not know whether VMs run on it"))
    if names := running(host):
        raise OperationError(gettext_noop("VMs still run on the host: %(names)s"), names=", ".join(names[:10]))


def ask(host, action):
    """Has the host's operating system shut down or restart, over SSH; False when that did not work."""
    if host.type != CONN_SSH:
        return False
    try:
        return subprocess.run(ssh(host), input=SCRIPT[action], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError, ValidationError):
        return False


def _now(host):
    return Compute.objects.get(pk=host.pk)


def _off(host):
    """Whether it is off: as its BMC says, or else when nothing of it answers any more."""
    if bmc.known(host):
        try:
            return bmc.state(host) == bmc.OFF
        except OperationError:
            pass
    return not lost.answers(_now(host))


def wait(test, seconds, late, **values):
    until = time.monotonic() + seconds
    while not test():
        if time.monotonic() > until:
            raise OperationError(late, **values)
        time.sleep(LOOK)


@register
class HostPower(Kind):
    name = "host.power"
    label = gettext_noop("Host power")

    def normalize(self, raw):
        if raw["action"] not in (OFF, ON, RESTART):
            raise PermissionDenied
        return {"compute": int(raw["compute"]), "action": raw["action"]}

    def validate(self, user, params):
        if not user.is_superuser:
            raise PermissionDenied
        refuse(Compute.objects.get(pk=params["compute"]), params["action"])

    def plan(self, user, params):
        host = Compute.objects.get(pk=params["compute"])
        return Plan(claims={claims.compute_key(host.pk): Claim.EXCLUSIVE}, resource=claims.compute_key(host.pk), label=host.name)

    def precheck(self, op, ctx):
        if op.user is None or not op.user.is_active:
            raise PermissionDenied
        self.validate(op.user, op.params)

    def run(self, op, ctx):
        host, action = Compute.objects.get(pk=op.params["compute"]), op.params["action"]
        ctx.record_intent()
        if action != ON:
            Compute.objects.filter(pk=host.pk).update(off_since=timezone.now())
        try:
            if action == OFF:
                self.shut_down(host, ctx)
                return {}
            if action == RESTART:
                ctx.set_phase(gettext_noop("Restarting the host"))
                if ask(host, RESTART):
                    wait(lambda: not lost.answers(_now(host)), GOES, gettext_noop("%(host)s was told to restart, but it still answers"), host=host.name)
                elif bmc.known(host):
                    self.shut_down(host, ctx)
                    bmc.switch(host, bmc.ON)
                else:
                    raise OperationError(gettext_noop("The host could not be restarted over SSH: its user must be root or allowed to by sudo"))
            else:
                ctx.set_phase(gettext_noop("Switching the host on"))
                bmc.switch(host, bmc.ON)
            ctx.set_phase(gettext_noop("Waiting for the host to start"))
            wait(lambda: _now(host).status, COMES, gettext_noop("%(host)s did not answer after it was started"), host=host.name)
        except Exception:
            self.is_fault(host)
            raise
        self.is_fault(host)
        return {}

    @staticmethod
    def shut_down(host, ctx):
        ctx.set_phase(gettext_noop("Shutting the host down"))
        if not ask(host, OFF):
            if not bmc.known(host):
                raise OperationError(gettext_noop("The host could not be powered off over SSH: its user must be root or allowed to by sudo"))
            bmc.ask_off(host)
        wait(lambda: _off(host), GOES, gettext_noop("%(host)s was told to shut down, but it is still on"), host=host.name)

    @staticmethod
    def is_fault(host):
        """From now on a host that does not answer is told of again."""
        Compute.objects.filter(pk=host.pk).update(off_since=None)

    def reconcile(self, op):
        host = Compute.objects.get(pk=op.params["compute"])
        if op.params["action"] == OFF and _off(host):
            return Outcome(Operation.SUCCEEDED)
        self.is_fault(host)
        if op.params["action"] != OFF and host.status:
            return Outcome(Operation.SUCCEEDED)
        return Outcome(Operation.FAILED, error=say(gettext_noop("The worker stopped before the host was seen to finish. Look at the host.")))

    def log_entry(self, op, state):
        words = {OFF: "shut down", ON: "switch on", RESTART: "restart"}[op.params["action"]]
        message = f"Compute {op.resource_label}: {words}"
        return op.resource_label, "", "", message if state == Operation.SUCCEEDED else f"{message} ({state})"


@never_cache
@superuser_only
@require_http_methods(["GET", "POST"])
def power(request, compute_id):
    host = get_object_or_404(Compute, pk=compute_id)
    if request.method == "POST":
        try:
            op = jobs.submit("host.power", request.user, {"compute": host.pk, "action": request.POST.get("action", "")}, request.POST.get("submission_key", ""))
        except claims.Busy as busy:
            messages.error(request, busy_message(busy, request.user))
        except (OperationError, libvirtError, jobs.SubmissionConflict) as err:
            messages.error(request, error_text(request, err))
        else:
            jobs.remember_job(request, op)
            return redirect("operations:job", op.pk)
        return redirect(reverse("host_power", args=[host.pk]))
    names, unread = [], False
    if host.status:
        try:
            names = running(host)
        except libvirtError:
            unread = True
    state = lost.power_of(host) if bmc.known(host) else None
    return render(request, "computes/power.html", {
        "compute": host, "names": names, "unread": unread, "bmc": bmc.known(host), "state": state, "ssh": host.type == CONN_SSH,
        "working": Operation.objects.filter(kind="host.power", resource=claims.compute_key(host.pk), state__in=Operation.ACTIVE).first(),
        "ready": host.status and host.maintenance and not names and not unread and not host.read_only})


@never_cache
@sensitive_post_parameters()
@superuser_only
@require_POST
def try_bmc(request):
    """Whether the BMC written in a host's form answers; nothing is saved."""
    host = Compute(name=_("the host"), bmc_address=request.POST.get("bmc_address", "").strip(), bmc_login=request.POST.get("bmc_login", "").strip(),
                   bmc_password=request.POST.get("bmc_password", ""))
    key = request.GET.get("host", "")
    if not host.bmc_password and key.isdecimal() and len(key) < 18:
        kept = Compute.objects.filter(pk=int(key)).first()
        if kept and kept.bmc_password:
            if kept.bmc_address != host.bmc_address:  # the kept one is not sent to a new address
                return JsonResponse({"ok": False, "text": _("Write the password again for another BMC.")})
            host.bmc_password = kept.bmc_password
    if not host.bmc_address:
        return JsonResponse({"ok": False, "text": _("Write the BMC's address first.")})
    try:
        state = bmc.state(host)
    except OperationError as err:
        return JsonResponse({"ok": False, "text": error_text(request, err)})
    return JsonResponse({"ok": True, "text": _("The BMC answers: the host is switched on.") if state == bmc.ON else _("The BMC answers: the host is switched off.")})


@never_cache
@sensitive_post_parameters()
@superuser_only
@require_POST
def find_bmc(request):
    """The address of the BMC of the host written in the form, as the host itself tells it; nothing is saved."""
    if request.POST.get("type") != str(CONN_SSH):
        return JsonResponse({"ok": False, "text": _("Only a host reached over SSH can be asked.")})
    host = Compute(name=_("the host"), hostname=request.POST.get("hostname", "").strip(), login=request.POST.get("login", "").strip())
    try:
        address, dhcp, names = bmc.find(host)
    except OperationError as err:
        return JsonResponse({"ok": False, "text": error_text(request, err)})
    text = _("The host's BMC has the address %(address)s. Write its password: no BMC tells that.") % {"address": address}
    if dhcp:
        text += " " + _("It got the address by DHCP: give it a fixed one, or it may change.")
    return JsonResponse({"ok": True, "text": text, "address": address, "login": "ADMIN" if "ADMIN" in names else names[0] if names else ""})


def forget_late(host, sample_at):
    """The host answers though it was switched off by the panel: it was started by hand."""
    if host.off_since and sample_at - host.off_since > timedelta(seconds=GOES):
        Compute.objects.filter(pk=host.pk).update(off_since=None)
