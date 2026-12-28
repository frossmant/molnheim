"""VMs that run and do nothing: a guest that hangs, or shows a blue screen, has not crashed for libvirt. One counts as frozen when its guest agent,
which has answered before, no longer does, and the VM neither reads or writes a disk nor sends anything on the network for as long. The agent is asked
only while a VM is that quiet."""
import logging

from django.utils.translation import gettext_noop
from libvirt import (
    VIR_CONNECT_GET_ALL_DOMAINS_STATS_NOWAIT,
    VIR_CONNECT_GET_ALL_DOMAINS_STATS_RUNNING,
    VIR_DOMAIN_STATS_BLOCK,
    VIR_DOMAIN_STATS_INTERFACE,
    VIR_ERR_AGENT_UNRESPONSIVE,
    libvirtError,
)

from operations import claims, jobs
from operations.alerts import alert
from operations.models import Operation
from operations.utils import say
from vrtManager.instance import agent_command
from vrtManager.util import OperationError

from . import focus
from .models import Cluster

logger = logging.getLogger(__name__)
QUIET = 300  # seconds without a sign of life until a VM is frozen
AGAIN = 1800  # seconds until one whose agent never answered is asked again


def work(host):
    """{uuid: what the VM has read, written and sent since it started}, or None when the host does not tell."""
    try:
        rows = host.connection.getAllDomainStats(VIR_DOMAIN_STATS_BLOCK | VIR_DOMAIN_STATS_INTERFACE,
                                                 VIR_CONNECT_GET_ALL_DOMAINS_STATS_RUNNING | VIR_CONNECT_GET_ALL_DOMAINS_STATS_NOWAIT)
    except (libvirtError, AttributeError):
        return None
    return {dom.UUIDString(): sum(value for key, value in values.items() if key.endswith((".rd.reqs", ".wr.reqs", ".tx.pkts"))) for dom, values in rows}


def answers(vm):
    """Whether the guest agent answers; None when there is none to ask: not installed, or not connected, as after it was stopped in the guest."""
    try:
        if not vm.proxy.is_agent_ready():
            return None
        agent_command(vm.proxy.instance, "guest-ping", timeout=5)
    except libvirtError as error:
        return False if error.get_error_code() == VIR_ERR_AGENT_UNRESPONSIVE else None
    return True


def look(cluster, hosts, crashing, now):
    """One look at the VMs that the cluster starts again. What was seen is in cluster.restarts["pulse"]: {uuid: {work, answered, asked, since, told}}."""
    tick, before = int(now.timestamp()), cluster.restarts.get("pulse", {})
    done = {host.pk: work(host) for host in hosts if host.status is True and not host.maintenance}
    by_pk, pulse = {host.pk: host for host in hosts}, {}
    for vm, _answer in crashing:
        amount = (done.get(vm.compute_id) or {}).get(vm.uuid)
        if amount is None:  # off, or its host does not tell
            continue
        vm.compute = by_pk[vm.compute_id]
        row = {"answered": False, "asked": 0, "since": 0, "told": False, **before.get(vm.uuid, {})}
        still = row.get("work") == amount
        row["work"] = amount
        if still or not row["answered"] and tick - row["asked"] > AGAIN:
            row["asked"], said = tick, answers(vm)
            if said is not False:
                row["answered"] = bool(said)
        else:
            said = True
        if said is False and still and row["answered"]:
            row["since"] = row["since"] or tick
        else:
            if row["told"] == "alert":
                alert(say(gettext_noop("%(vm)s is frozen"), vm=vm.name), say(gettext_noop("It shows signs of life again.")), event="vm.fault", resolved=True, vm=vm,
                      path=f"/instances/{vm.pk}/")
            row.update(since=0, told=False)
        if row["since"] and tick - row["since"] >= QUIET and not row["told"]:
            row["told"] = _act(cluster, vm, tick)
        pulse[vm.uuid] = row
    # what the look at crashes wrote a moment ago stays
    held = Cluster.objects.filter(pk=cluster.pk).values_list("restarts", flat=True).first() or {}
    Cluster.objects.filter(pk=cluster.pk).update(restarts={**held, "pulse": pulse})


def _hang(cluster, vm):
    answer = focus.answers([vm.compute], cluster).get(vm.pk)
    return answer.hang if answer else Cluster.TELL


def _act(cluster, vm, tick):
    """How it is dealt with: "job", started again, or "alert", told of; False while a job works on it."""
    from .rescue import _user

    if Operation.objects.filter(resource=claims.instance_key(vm.uuid), state__in=Operation.ACTIVE).exists():
        return False
    user = _user()
    # once in the hour: a VM that freezes again at once is one to look at
    last = Operation.objects.filter(kind="instance.restart_frozen", resource=claims.instance_key(vm.uuid)).order_by("-created_at").first()
    if _hang(cluster, vm) == Cluster.RESTART and user and not (last and tick - last.created_at.timestamp() < 3600):
        try:
            jobs.submit("instance.restart_frozen", user, {"instance": vm.pk}, f"frozen-{vm.pk}-{tick}")
        except claims.Busy:
            return False
        except (libvirtError, jobs.SubmissionConflict) as error:
            logger.warning("%s is frozen and was not started again: %s", vm.name, error)
        else:
            return "job"
    alert(say(gettext_noop("%(vm)s is frozen"), vm=vm.name), say(gettext_noop(
        "Its guest agent has not answered for %(minutes)s minutes, and it has not used its disks or network. Look at its console."), minutes=QUIET // 60),
        event="vm.fault", vm=vm, path=f"/instances/{vm.pk}/")
    return "alert"


def refuse_alive(vm):
    """The job's own look, right before it forces the VM off."""
    if answers(vm) is not False:
        raise OperationError(gettext_noop("The guest agent answers again, so the VM was not restarted."))
