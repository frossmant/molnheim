"""The job that has SUSE Multi-Linux Manager or Uyuni install a VM's or host's missing patches, and follows it there.
The panel signs in to no guest: the server does the work, as when it is scheduled on its own pages."""
import time
from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.utils import timezone
from django.utils.translation import gettext_noop as _

from operations import claims
from operations.jobs import Cancelled, Kind, Outcome, Plan, register
from operations.models import Claim, Operation
from operations.utils import say
from vrtManager.util import OperationError

from .client import Client, PatchError, Refused
from .models import BeforeSnapshot, PatchServer, PatchState
from .reader import missing

INSTALL = "patches:install"
AT_ONCE = 2  # the others wait: a worker slot each, and not every VM of a service at once
LOOK_EVERY = 15  # seconds
START_WITHIN = timedelta(minutes=45)  # of its server action: a system that is off or lost never takes it up
SILENT = timedelta(minutes=30)  # the server may be the one that is patched
MOST = 500  # patches of a job
SECURITY, ALL, CHOSEN = "security", "all", "chosen"


def server_or_refuse():
    server = PatchServer.current()
    if server is None or not server.enabled or not server.installs:
        raise OperationError(_("Installing patches is turned off under Administration, Patch management"))
    return server


def _state(pk):
    state = PatchState.objects.select_related("instance__compute", "compute").filter(pk=pk).first()
    if state is None or state.host is None:
        raise OperationError(_("The system is no longer known to the patch management"))
    return state


def _superuser(user):
    if user is None or not user.is_active or not user.is_superuser:
        raise PermissionDenied


def _ready(state):
    """A host's libvirt and QEMU may be among the patches: its VMs are moved away first."""
    if state.compute_id and not state.compute._in_maintenance_now():
        raise OperationError(_("Put %(host)s in maintenance first: patches of a host can restart libvirt under its VMs"), host=state.compute.name)
    if state.host.read_only:
        raise OperationError("Read-only compute")


def stage(client, system, action):
    """(state, message) of the system in an action of the server: "done", "failed" or "open"."""
    for method, found in (("schedule/listCompletedSystems", "done"), ("schedule/listFailedSystems", "failed")):
        for row in client.get(method, actionId=action):
            if row["server_id"] == system:
                return found, str(row.get("message") or "").strip()
    return "open", ""


def standing(client, op):
    """(actions still open, what the failed ones said)"""
    still, failures = [], []
    for action in op.intent.get("actions", ()):
        state, message = stage(client, op.intent["system"], action)
        if state == "open":
            still.append(action)
        elif state == "failed":
            failures.append(message or "?")
    return still, failures


@register
class InstallPatches(Kind):
    name = "patches.install"
    label = _("Install patches")
    cancellable = True  # until the system has taken it up
    time_limit = 4 * 3600

    def normalize(self, raw):
        which = str(raw.get("which", SECURITY))
        names = sorted({str(name)[:255] for name in raw.get("names", ())}) if which == CHOSEN else []
        if which not in (SECURITY, ALL, CHOSEN) or (which == CHOSEN and not names):
            raise OperationError(_("Choose which patches to install"))
        if len(names) > MOST:
            raise OperationError(_("At most %(count)s patches can be chosen: install all of them instead"), count=MOST)
        return {"state": int(raw["state"]), "which": which, "names": names, "restart": bool(raw.get("restart")),
                "snapshot": str(raw.get("snapshot") or "")}

    def limits(self, params):
        return {INSTALL: AT_ONCE}

    def plan(self, user, params):
        _superuser(user)
        server_or_refuse()
        state = _state(params["state"])
        _ready(state)
        host, vm = state.host, state.instance
        key = claims.instance_key(vm.uuid) if vm else claims.compute_key(host.pk)
        # one that waits holds its VM only once it starts
        waiting = Operation.objects.filter(kind=self.name, resource=key, state=Operation.QUEUED).first()
        if waiting:
            raise claims.Busy(waiting.resource, waiting)
        held = {key: Claim.EXCLUSIVE, INSTALL: Claim.SHARED}
        if vm:
            held[claims.compute_key(host.pk)] = Claim.SHARED
        return Plan(claims=held, resource=key, label=f"{host.name}/{vm.name}" if vm else host.name,
                    queue_on=frozenset({INSTALL, *([key] if params["snapshot"] else [])}),  # after the snapshot's job
                    intent={"compute": host.pk, "uuid": vm.uuid if vm else "", "system": state.system})

    def precheck(self, op, ctx):
        _superuser(op.user)
        server_or_refuse()
        _ready(_state(op.params["state"]))
        if op.params["snapshot"]:
            taken = Operation.objects.filter(pk=op.params["snapshot"]).first()
            if taken is None or taken.state != Operation.SUCCEEDED:
                raise OperationError(_("The snapshot before it was not taken, so nothing was installed"))

    def run(self, op, ctx):
        server, system = server_or_refuse(), op.intent["system"]
        ctx.set_phase(_("Asking which patches are missing"))
        try:
            with Client(server) as client:
                rows = [row for row in client.get("system/getRelevantErrata", sid=system) if self._wanted(op, row)][:MOST]
                if not rows:
                    if op.params["restart"]:  # installed before, and not restarted since
                        ctx.record_intent(patches=[], reboot=False, actions=[])
                        self._restart(op, ctx, server)
                    self._keep(op)
                    return {"warning": say(_("None of the patches is missing any more: nothing was installed"))}
                ctx.record_intent(patches=[str(row["advisory_name"]) for row in rows], reboot=any(row.get("reboot_suggested") for row in rows))
                actions = self._schedule(ctx, client, "system/scheduleApplyErrata", errataIds=[row["id"] for row in rows])
            ctx.record_intent(actions=actions, since=timezone.now().isoformat())
            ctx.set_phase(_("Installing the patches"))
            self._follow(op, ctx, server)
            result = {"changes": op.intent["patches"][:100]}
            if op.params["restart"]:
                self._restart(op, ctx, server)
        except PatchError as error:
            raise OperationError(_("The patch management: %(error)s"), error=str(error)) from None
        self._read(op, server)
        self._keep(op)
        return result

    @staticmethod
    def _keep(op):
        """From now on the days of the snapshot before it count (plans.clean_up)."""
        taken = Operation.objects.filter(pk=op.params["snapshot"]).first() if op.params["snapshot"] else None
        if taken:
            BeforeSnapshot.objects.filter(instance=taken.params["instance"], name=taken.params["name"]).update(installed_at=timezone.now())

    @staticmethod
    def _wanted(op, row):
        which = op.params["which"]
        if which == CHOSEN:
            return str(row["advisory_name"]) in op.params["names"]
        return which == ALL or str(row.get("advisory_type")).lower() == "security advisory"

    @staticmethod
    def _schedule(ctx, client, method, **params):
        try:
            made = client.post(method, sid=ctx.op.intent["system"], earliestOccurrence=timezone.now().strftime("%Y-%m-%dT%H:%M:%SZ"), **params)
        except Refused as error:
            if "actions" not in ctx.op.intent:
                ctx.record_intent(refused=True)  # nothing began there
            if error.status == 403:
                raise OperationError(_("The panel's user on the server may only read. Give it the right to schedule there")) from None
            raise
        return [int(action) for action in (made if isinstance(made, list) else [made])]

    def _follow(self, op, ctx, server):
        """Until every action has ended there; raises when one failed."""
        began = heard = timezone.now()
        settled = False  # it can no longer be called back
        while True:
            time.sleep(LOOK_EVERY)
            now = timezone.now()
            op.refresh_from_db(fields=["cancel_requested"])
            try:
                with Client(server) as client:
                    still, failures = standing(client, op)
                    heard = now
                    if not still:
                        break
                    late = now - began > START_WITHIN
                    if (op.cancel_requested or late) and not settled:
                        try:
                            client.post("schedule/cancelActions", actionIds=still)
                        except Refused:  # the system has taken it up
                            settled = True
                            if op.cancel_requested:
                                ctx.set_phase(_("The system has begun: it cannot be stopped now"))
                        else:
                            ctx.record_intent(withdrawn=True)
                            if op.cancel_requested:
                                raise Cancelled
                            raise OperationError(_("The system did not begin within 45 minutes, so the installation was withdrawn. "
                                                   "Is it running, and does it report to the server?"))
            except PatchError:  # not for long: the server restarts, or is itself what is patched
                if now - heard > SILENT:
                    raise
        if failures:
            raise OperationError(_("The installation failed there: %(error)s"), error=" · ".join(failures)[:1500])

    def _restart(self, op, ctx, server):
        with Client(server) as client:
            due = op.intent["reboot"] or op.intent["system"] in {row["id"] for row in client.get("system/listSuggestedReboot")}
            if not due:
                return
            if not op.intent["uuid"] and self._runs_vms(op):
                raise OperationError(_("The patches are installed, but the host was not restarted: VMs run on it"))
            ctx.set_phase(_("Restarting the system"))
            actions = self._schedule(ctx, client, "system/scheduleReboot")
        ctx.record_intent(actions=[*op.intent["actions"], *actions], restarting=True)
        self._follow(op, ctx, server)

    @staticmethod
    def _runs_vms(op):
        return any(dom.isActive() for dom in _state(op.params["state"]).compute.proxy.wvm.listAllDomains())

    @staticmethod
    def _read(op, server):
        """What it misses now; the server tells of the rest when it is read as a whole."""
        try:
            with Client(server) as client:
                PatchState.objects.filter(pk=op.params["state"]).update(**missing(client, op.intent["system"]))
        except PatchError:
            pass
        PatchServer.objects.filter(pk=server.pk).update(asked=True)

    def cancel(self, op):
        """run looks for it."""

    def reconcile(self, op):
        """After the worker was restarted, or an error: what the server tells of the actions."""
        if op.intent.get("refused") or op.intent.get("withdrawn"):
            return Outcome(Operation.FAILED)
        if "actions" not in op.intent:
            return Outcome(Operation.UNCERTAIN, error=say(_("It is not known whether the server took the installation: see the system's events there")))
        server = PatchServer.current()
        if server is None:
            return Outcome(Operation.UNCERTAIN, error=say(_("The patch management is no longer connected")))
        with Client(server) as client:
            still, failures = standing(client, op)
        if still:
            return Outcome(Operation.RUNNING, phase=_("Installing the patches"))
        self._read(op, server)
        if failures:
            return Outcome(Operation.FAILED, error=say(_("The installation failed there: %(error)s"), error=" · ".join(failures)[:1500]))
        self._keep(op)
        result = {"changes": op.intent["patches"][:100]}
        if op.params["restart"] and op.intent.get("reboot") and not op.intent.get("restarting"):
            result["warning"] = say(_("The patches are installed, but the system was not restarted"))
        return Outcome(Operation.SUCCEEDED, result=result)

    def log_entry(self, op, state):
        host, _sep, vm = op.resource_label.rpartition("/") if op.intent.get("uuid") else (op.resource_label, "", "")
        count = len(op.intent.get("patches", ()))
        message = f"{'VM ' + vm if vm else 'Compute ' + host}: install {count or op.params['which']} patches"
        return host, vm or "-", op.intent.get("uuid", ""), message if state == Operation.SUCCEEDED else f"{message} ({state})"
