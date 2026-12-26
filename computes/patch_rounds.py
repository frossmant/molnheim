"""A maintenance round that goes by itself: for each host of a cluster in turn its VMs move away, the patch management
installs its patches and restarts it, and the VMs come back. The worker takes the next step at each pass. What does not go
as planned stops the round, with the host as it is, until an administrator goes on or ends it."""
import logging
import threading
from datetime import timedelta
from types import SimpleNamespace

from django.db import close_old_connections, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext, gettext_noop
from libvirt import libvirtError

from logs import audit as log
from operations import claims, jobs
from operations.alerts import alert
from operations.models import Operation
from operations.utils import said, say
from vrtManager.util import ConnectionFailed, OperationError

from . import focus
from .models import Compute, MaintenanceRound

logger = logging.getLogger(__name__)
RESTART = timedelta(minutes=45)  # until a host answers again
_running = None


class Stop(Exception):
    """Why the round does not go on, as a message (operations.utils.say)."""

    def __init__(self, text, **values):
        super().__init__(text)
        self.message = say(text, **values)


def leave(compute, user):
    """(moves of its running VMs to the cluster's other hosts, [(VM, why it cannot move)])"""
    from computes.views import read_fleet

    from .apart import Apart
    from .balance import spread
    from .reach import Reach

    cluster = SimpleNamespace(contains=lambda host: host.pk == compute.pk or host.shares_cluster(compute))
    _computes, hosts, instances, loads, room, sizes = read_fleet(cluster=cluster, leaving=True)
    if compute.pk not in hosts:
        raise Stop(gettext_noop("%(host)s does not answer"), host=compute.name)
    others = {pk: host for pk, host in hosts.items() if pk != compute.pk and not host.maintenance and not host.read_only}
    reach, vms, stuck = Reach(SimpleNamespace(user=user)), [], []
    names, stays = {}, set(focus.staying(list(hosts.values())).values_list("pk", flat=True))
    for vm in instances:
        if vm.compute_id != compute.pk or not vm.info or vm.info[0] == 5:
            continue  # one that is shut off stays: the host's restart does it no harm
        names[vm.pk] = vm.name
        if vm.pk in stays:
            stuck.append((vm.name, gettext("It is set to stay on its host")))
            continue
        refusals = {host.pk: reach.refusal(vm, host) for host in others.values()}
        can_go = {pk for pk, refusal in refusals.items() if refusal is None}
        if can_go:
            vms.append((vm.pk, vm.info[2], vm.info[3], True, can_go))
        else:
            stuck.append((vm.name, str(next(iter(refusals.values()), ""))))
    placed, _after = spread({pk: loads[pk] for pk in others}, vms, room.only(others), sizes, Apart.read())
    stuck += [(names[vm[0]], "") for vm in vms if vm[0] not in placed]
    return [(pk, target) for pk, target in placed.items()], stuck


def _wanted(state, which):
    return state.security if which == "security" else state.total


def _start(row, compute):
    """Puts the host in maintenance and moves its VMs away, both or neither."""
    moves, stuck = leave(compute, row.owner)
    if stuck:
        raise Stop(gettext_noop("%(host)s was not started: these VMs cannot move to another host: %(names)s"), host=compute.name,
                   names=", ".join(f"{name} ({why})" if why else name for name, why in stuck[:10]))
    from .jobs import parallel_limit

    with transaction.atomic():
        now = timezone.now()
        if moves:
            now = jobs.submit("host.bulk_migrate", row.owner, {"compute": compute.pk, "parallel": min(2, parallel_limit()), "moves": moves,
                                                               "maintenance": True}, _key(row, compute, "leave"), by=jobs.PANEL).created_at
        Compute.objects.filter(pk=compute.pk).update(maintenance_since=now)
    log.write(jobs.PANEL, compute.name, "-", f"Compute {compute.name}: maintenance on (patch round)", True)
    _note(row, {"host": compute.pk, "since": timezone.now().isoformat()})


def _finish(row, compute):
    """Takes the host out of maintenance and brings its VMs back."""
    from .jobs import brought_away, parallel_limit

    with transaction.atomic():
        moves, op = brought_away(compute), None
        if moves:
            op = jobs.submit("host.bring_back", row.owner, {"compute": compute.pk, "moves": moves, "parallel": min(2, parallel_limit())},
                             _key(row, compute, "back"), by=jobs.PANEL)
        Compute.objects.filter(pk=compute.pk).update(maintenance_since=None)
        row.done = [*row.done, compute.pk]
        row.step = {**row.step, "back": str(op.pk) if op else ""}
        row.save(update_fields=["done", "step"])
    log.write(jobs.PANEL, compute.name, "-", f"Compute {compute.name}: maintenance off (patch round)", True)


def _key(row, compute, what):
    return f"round-{row.pk}-{row.tries}-{compute.pk}-{what}"


def _note(row, step):
    row.step = step
    MaintenanceRound.objects.filter(pk=row.pk).update(step=step)


def _job(pk):
    return Operation.objects.filter(pk=pk).first() if pk else None


def _in_hand(row, compute, stage):
    """The next step of the host that is in maintenance."""
    from patches.models import PatchState

    step = row.step if row.step.get("host") == compute.pk else {"host": compute.pk, "since": timezone.now().isoformat()}
    late = timezone.now() - parse_datetime(step["since"]) > RESTART
    installing = _job(step.get("install"))
    if installing and installing.state in Operation.ACTIVE:
        return
    if installing and installing.state != Operation.SUCCEEDED:
        raise Stop(gettext_noop("The patches of %(host)s were not installed: see its job"), host=compute.name)
    if installing and not step.get("installed"):
        return _note(row, {**step, "installed": True, "since": timezone.now().isoformat()})  # the host may have restarted just now
    if stage in ("away", "unknown"):
        if late:
            raise Stop(gettext_noop("%(host)s has not answered for 45 minutes"), host=compute.name)
        return None if step is row.step else _note(row, step)
    if stage == "occupied":
        raise Stop(gettext_noop("VMs still run on %(host)s: move them or shut them down, then go on"), host=compute.name)
    if step.get("installed"):
        return _finish(row, compute)
    state = PatchState.objects.filter(compute=compute).first()
    if state is None or not _wanted(state, row.which) and not state.reboot:
        return _finish(row, compute)
    op = jobs.submit("patches.install", row.owner, {"state": state.pk, "which": row.which, "restart": True}, _key(row, compute, "install"), by=jobs.PANEL)
    _note(row, {**step, "install": str(op.pk)})


def advance(row):
    """One step of a round, or none while a job of it runs."""
    from computes.views import read_hosts
    from patches.models import PatchServer, PatchState

    from .rounds import stage

    row.owner = jobs.standing_in(row.owner)  # not saved: who started it is kept
    if row.owner is None:
        raise Stop(gettext_noop("There is no active administrator for its jobs to run as"))
    server = PatchServer.current()
    if server is None or not server.enabled or not server.installs:
        raise Stop(gettext_noop("Installing patches is turned off under Administration, Patch management"))
    back = _job(row.step.get("back"))
    if back and back.state in Operation.ACTIVE:
        return
    if back and back.state != Operation.SUCCEEDED:
        raise Stop(gettext_noop("Not every VM came back to its host: see the job"))
    hosts = [host for host in Compute.objects.order_by("name").prefetch_related("tags") if row.cluster.contains(host)]
    read_hosts(hosts)
    stages = {host.pk: stage(host, row.done)[0] for host in hosts}
    if any(found in ("leaving", "returning") for found in stages.values()):
        return
    for host in hosts:
        if stages[host.pk] not in ("done", "waiting"):
            return _in_hand(row, host, stages[host.pk])
    for host in hosts:
        if stages[host.pk] != "waiting":
            continue
        state = PatchState.objects.filter(compute=host).first()
        if state is None or not _wanted(state, row.which) and not state.reboot:  # nothing to do on it
            MaintenanceRound.objects.filter(pk=row.pk).update(done=[*row.done, host.pk])
            return
        if host.status is not True:
            raise Stop(gettext_noop("%(host)s does not answer"), host=host.name)
        return _start(row, host)
    MaintenanceRound.objects.filter(pk=row.pk).update(automatic=False, step={})
    alert(say(gettext_noop("Every host of %(cluster)s is patched"), cluster=row.cluster.name), say("%(message)s", message=str(row.cluster)),
          event="cluster.patched", level="info", path="/computes/")


def step_all():
    for row in MaintenanceRound.objects.filter(automatic=True, stopped=[]).select_related("cluster", "owner"):
        try:
            advance(row)
        except (claims.Busy, ConnectionFailed):
            continue  # at the next pass
        except (Stop, OperationError, libvirtError, ValueError, jobs.SubmissionConflict) as error:
            message = error.message if isinstance(error, Stop) else said(error)
            MaintenanceRound.objects.filter(pk=row.pk).update(stopped=message)
            alert(say(gettext_noop("Patching the hosts of %(cluster)s stopped"), cluster=row.cluster.name), message, event="cluster.patched", path="/computes/")


def run():
    """The worker's periodic task: hosts are asked, one of them may be slow, so it has a thread of its own."""
    global _running
    if _running and _running.is_alive() or not MaintenanceRound.objects.filter(automatic=True, stopped=[]).exists():
        return

    def work():
        try:
            step_all()
        except Exception:
            logger.exception("a patch round failed")
        finally:
            close_old_connections()

    _running = threading.Thread(target=work, name="patch-rounds", daemon=True)
    _running.start()
