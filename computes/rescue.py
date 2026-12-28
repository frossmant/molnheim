"""What a redundancy group promises when something fails (computes.focus): VMs that are to go on are started on another host, without an administrator.

A host that is lost: only after the panel and another host of the cluster have both failed to reach it, nobody has written to its VMs' disks since, and
its BMC says that its power is off, which the panel switches off for this. Whatever is missing for that, the panel does nothing and tells why: a VM that
runs on two hosts destroys its disks. The checks of each VM (computes.lost.ready) come after it.

A VM that crashes while its host runs on: it starts where it was, or moves to another host and starts there, as its group or the VM says (Cluster.CRASHES)."""
import logging
import subprocess
import threading
import time
from datetime import datetime, timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import close_old_connections, transaction
from django.db.models import Max
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_noop
from libvirt import VIR_DOMAIN_SHUTOFF, VIR_DOMAIN_SHUTOFF_CRASHED, VIR_DOMAIN_SHUTOFF_SHUTDOWN, libvirtError

from logs import audit as log
from operations import claims, jobs
from operations.alerts import alert
from operations.models import Operation
from operations.utils import said, say
from vrtManager.connection import CONN_SSH
from vrtManager.util import OperationError

from . import bmc, elsewhere, failover, focus, frozen, lost, redundancy, spare
from .models import Cluster, Compute, Loss
from .remote import ssh, words

logger = logging.getLogger(__name__)
UNTIL = timedelta(hours=1)  # after a host is taken for lost: later, whether its VMs are still wanted is for an administrator to say
STEADY = timedelta(minutes=10)  # that a host answers again before its VMs move back to it
TRIES, APART = 3, timedelta(minutes=5)  # starts of a VM of a lost host, and the time between two
CRASHES, WITHIN = 3, 3600  # a VM that crashes more often than this in so many seconds is left off
SEEN = 600  # seconds a reading of the running VMs holds for
RUNS = (1, 2, 3, 4, 7)  # the states of a VM that is on
KINDS = ("instance.restart_here", "instance.restart_elsewhere")
ROUNDS = 120  # looks in a row while VMs wait for others
LAST = (10**6, 0)  # the place and wait of a VM without one
_running = None


class No(Exception):
    """Why a host's VMs are not started elsewhere, as a message (operations.utils.say)."""

    def __init__(self, text, **values):
        super().__init__(text)
        self.message = say(text, **values)


def _user():
    """Who the jobs run as: any active superuser, as nobody asked for them."""
    return get_user_model().objects.filter(is_superuser=True, is_active=True).order_by("pk").first()


def _save(host, **values):
    host.rescue = {**host.rescue, **values}
    Compute.objects.filter(pk=host.pk).update(rescue=host.rescue)


def _step(host, message, **values):
    """A line of the history of this loss."""
    row = Loss.objects.filter(compute=host, ended=None).first()
    if row:
        row.steps = [*row.steps, [timezone.now().timestamp(), message]]
        Loss.objects.filter(pk=row.pk).update(steps=row.steps, **values)


def _tell(host, message):
    """Once for each message."""
    if host.rescue.get("message") == message:
        return
    _save(host, message=message)
    _step(host, message)
    alert(say(gettext_noop("%(host)s is lost"), host=host.name), message, event="host.rescue", compute=host, path=reverse("host_failure", args=[host.pk]))


# -- a host that is lost -----------------------------------------------------

def reached_by(peer, host):
    """Whether another host of the cluster reaches it; None when that one cannot be asked."""
    if peer.type != CONN_SSH:
        return None
    name, _sep, port = host.hostname.partition(":") if host.hostname.count(":") == 1 else (host.hostname, "", "")
    script = f"export LC_ALL=C\nset -- {words(name.strip('[]'), port if port.isdecimal() else '22')}\n" + """\
if ping -c 2 -W 2 "$1" >/dev/null 2>&1; then echo yes; exit; fi
said=$(timeout 5 bash -c 'exec 3<>"/dev/tcp/$0/$1"' "$1" "$2" 2>&1) && { echo yes; exit; }
case "$said" in *refused*) echo yes ;; *) echo no ;; esac
"""
    try:
        done = subprocess.run(ssh(peer), input=script.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError, ValidationError):
        return None
    return {b"yes": True, b"no": False}.get(done.stdout.strip())


def check(host, since, peers, vms):
    """Refuses (No) to take the host for lost while anything of it may still run."""
    if lost.answers(host):
        raise No(gettext_noop("%(host)s does not answer libvirt, but it still answers on the network. Its VMs may still run, so nothing was started elsewhere."), host=host.name)
    asked = [(peer, reached_by(peer, host)) for peer in peers]
    if peer := next((peer for peer, answer in asked if answer), None):
        raise No(gettext_noop("The panel does not reach %(host)s, but %(peer)s does. It still runs, so nothing was started elsewhere."), host=host.name, peer=peer.name)
    if not any(answer is False for _peer, answer in asked):
        raise No(gettext_noop("No other host of the cluster could be asked whether it reaches %(host)s, so nothing was started elsewhere."), host=host.name)
    disks = sorted({path for vm in vms if (xml := lost.latest_xml(vm)) for path in lost._needs(lost.etree.fromstring(xml))[0]})
    if disks:
        peer = next(peer for peer, answer in asked if answer is False)
        written = lost.look(peer, disks, [], [])[0]
        if path := next((path for path, (at, _kind) in written.items() if at > since.timestamp() + lost.LATE), None):
            raise No(gettext_noop("%(host)s does not answer, but the disk %(path)s was written since. Its VMs still run, so nothing was started elsewhere."),
                     host=host.name, path=path)


def cut(host):
    """Sees to it that the host is off, through its BMC."""
    if not bmc.known(host):
        raise No(gettext_noop("%(host)s has no BMC address, so the panel cannot make sure that it is off. Switch it off and start its VMs elsewhere yourself."), host=host.name)
    if Compute.objects.filter(bmc_address=host.bmc_address).exclude(pk=host.pk).exists():
        raise No(gettext_noop("%(host)s has the BMC address of another host, so the panel does not use it. Start its VMs elsewhere yourself."), host=host.name)
    try:
        if bmc.state(host) != bmc.OFF:
            if lost.answers(host):  # back in the last moment
                raise No(gettext_noop("%(host)s answers again"), host=host.name)
            bmc.switch(host, bmc.OFF)
            _step(host, say(gettext_noop("Switched off through its BMC")))
            log.write("system", host.name, "-", f"Compute {host.name}: switched off through its BMC, as it was lost", True)
    except OperationError as error:
        raise No(gettext_noop("%(host)s is lost, but its BMC could not make sure that it is off: %(error)s Switch it off and start its VMs elsewhere yourself."),
                 host=host.name, error=said(error)) from error


def _placed(host, vms, tries, first):
    """{VM: host} and the names of those that go nowhere. first: those that get their room before the others."""
    peers, room = lost._others(None, host)
    where = failover.Where([*peers, host], Cluster.of(host))
    fits = {}  # {host: the VMs whose disks and networks it has}, asked now
    for peer in peers:
        there = [vm for vm in vms if peer.pk in where.of(vm)]
        try:
            fits[peer.pk] = {pk for pk, why in elsewhere.ask(there, peer).items() if not why} if there else set()
        except libvirtError as error:
            logger.warning("%s could not be asked for disks: %s", peer.name, error)
    rows = lost.outlook(vms, {vm.uuid for vm in vms}, peers, room, None, alive=False, first=[(roomy := focus.roomy([host])) & {vm.pk for vm in first}, roomy, {vm.pk for vm in first}],
                        where=lambda vm: {pk for pk in where.of(vm) if vm.pk in fits.get(pk, ())}, near=where.of_first)
    goes, nowhere = {}, []
    for vm in rows:
        target = next((pk for pk, _name, chosen in vm.choices if chosen), None)
        if target is None:
            nowhere.append(vm.name)
            continue
        been = {pk for _at, pk in tries.get(vm.uuid, [])}
        if target in been:  # it did not start there: another host may take it
            target = next((pk for pk, _name, _chosen in vm.choices if pk not in been and room[pk] >= vm.memory and vm.pk in fits.get(pk, ())), target)
        goes[vm.pk] = target
    return goes, nowhere


def ready_for_next(host, now):
    """Whether the VMs of the place before are started, the time to wait after them is over, and the guest agents it waits for answer."""
    from instances.models import Instance
    from power.models import StartOrder

    begun = Operation.objects.filter(kind="instance.start_elsewhere", params__source=host.pk, created_at__gte=datetime.fromtimestamp(host.rescue["off"], timezone.get_current_timezone()))
    if begun.filter(state__in=Operation.ACTIVE).exists():
        return False
    last = begun.filter(state=Operation.SUCCEEDED).aggregate(last=Max("finished_at"))["last"]
    if last is None:
        return True
    if now < last + timedelta(seconds=host.rescue.get("wait", 0)):
        return False
    asked = Instance.objects.filter(pk__in=host.rescue.get("agents", [])).exclude(compute=host).select_related("compute")
    return now >= last + timedelta(seconds=StartOrder.AGENT_WAIT) or all(frozen.answers(vm) for vm in asked)


def start(host, vms, now, user):
    """Queues the jobs of the VMs still on the lost host. In the start order: those of a place when the ones before have started, or could not, and
    their time to wait is over; they get their room first. Whether more are to follow."""
    from power.models import StartOrder

    tries = {uuid: list(rows) for uuid, rows in host.rescue.get("tries", {}).items()}
    places = {pk: (place, wait) for pk, place, wait in StartOrder.objects.filter(instance__in=vms).values_list("instance", "place", "wait")}
    fresh = [vm for vm in vms if vm.uuid not in tries]
    due = [vm for vm in vms if 0 < len(tries.get(vm.uuid, [])) < TRIES and now.timestamp() - tries[vm.uuid][-1][0] > APART.total_seconds()
           and not Operation.objects.filter(resource=claims.instance_key(vm.uuid), state__in=Operation.ACTIVE).exists()]
    values = {}
    if fresh and ready_for_next(host, now):
        place = min(places.get(vm.pk, LAST)[0] for vm in fresh)
        turn = [vm for vm in fresh if places.get(vm.pk, LAST)[0] == place]
        values["wait"] = max(places.get(vm.pk, LAST)[1] for vm in turn)
        values["agents"] = list(StartOrder.objects.filter(instance__in=turn, agent=True).values_list("instance", flat=True))
        due += turn
    if not due:
        return bool(fresh)
    goes, nowhere = _placed(host, [*due, *(vm for vm in fresh if vm not in due)], tries, due)
    queued = 0
    for vm in sorted(due, key=lambda vm: (places.get(vm.pk, LAST)[0], vm.name)):
        count, target = len(tries.get(vm.uuid, [])), goes.get(vm.pk, 0)
        if target:
            try:
                jobs.submit("instance.start_elsewhere", user, {"instance": vm.pk, "source": host.pk, "target": target},
                            f"rescue-{vm.pk}-{int(datetime.fromisoformat(host.rescue['since']).timestamp())}-{count}")
            except claims.Busy:
                continue  # at the next pass
            except (OperationError, jobs.SubmissionConflict) as error:
                logger.warning("%s was not started elsewhere: %s", vm.name, error)
                nowhere.append(vm.name)
            else:
                queued += 1
        tries.setdefault(vm.uuid, []).append([now.timestamp(), target])
    _save(host, tries=tries, **values)
    if nowhere:
        _tell(host, say(gettext_noop("%(host)s was lost and is switched off. No other host can take these VMs now: %(names)s"), host=host.name, names=", ".join(sorted(nowhere)[:20])))
    elif queued:
        _tell(host, say(gettext_noop("%(host)s was lost and is switched off. Its VMs start on the other hosts of the cluster, and it stays in maintenance until you end that."), host=host.name))
    return any(vm.uuid not in tries for vm in vms)


def _of_others(cluster, host, other, others, gone):
    """Whether another host that does not answer is no matter of this one's: it is in no redundancy group, or another, and the hosts of this one that answer
    the panel reach each other, so that the network between them is fine."""
    own = set().union(*map(failover.hosts_in, failover.groups_of(cluster, host.pk)))
    if not own or other.pk in own:
        return False
    here = [peer for peer in others if peer.pk in own and peer.pk not in gone and peer.status is True]
    return bool(here) and all(reached_by(peer, following) for peer, following in zip(here, here[1:] + here[:1]) if peer.pk != following.pk)


def follow(cluster, host, hosts, gone, vms, now):
    """The next step for a host that does not answer; whether more is to come soon."""
    since = gone[host.pk]
    if host.rescue.get("since") != since.isoformat():
        host.rescue = {"since": since.isoformat()}  # another loss
        Loss.objects.filter(compute=host, ended=None).update(ended=now)
        Loss.objects.create(compute=host, cluster=cluster, began=since, steps=[[now.timestamp(), say(gettext_noop("Taken for lost: no answer for %(minutes)s minutes"),
                                                                                                    minutes=failover.behaviour(cluster, host.pk).lost_after)]])
        _save(host)
    user = _user()
    if user is None:
        return False
    if not host.rescue.get("off"):
        others = [other for other in hosts if other.pk != host.pk and not other.maintenance and not other.read_only]
        # a whole side of a redundancy group may be lost at once, and where that is wanted A and B, for C to take over
        side, sites, wanted = redundancy.lost_with(cluster, host)
        disaster = bool(sites) and not any(other.pk in sites and other.status is True for other in hosts)
        same = {other.pk for other in others if other.pk in (sites if disaster and wanted else side) and other.pk in gone}
        if [other for other in others if other.pk in gone and other.pk not in same and not other.off_since and not _of_others(cluster, host, other, others, gone)]:
            if disaster:
                raise No(gettext_noop("A and B of its redundancy group are both lost. Make sure that their hosts are off, then start the VMs on C from the page of each host."))
            raise No(gettext_noop("More hosts of the cluster do not answer than it is to bear. The fault may be in the network, so nothing was started elsewhere."))
        peers = [other for other in others if other.pk not in same and other.status is True]
        if not peers:
            raise No(gettext_noop("No other host of the cluster can take the VMs of %(host)s."), host=host.name)
        check(host, since, peers, vms)
        cut(host)
        _save(host, off=now.timestamp())
        if Compute.objects.filter(pk=host.pk, maintenance_since=None).update(maintenance_since=now):  # nothing starts there by the panel when it is back
            log.write("system", host.name, "-", f"Compute {host.name}: maintenance on, as it was lost", True)
    return start(host, vms, now, user)


def back(cluster, host, now):
    """A lost host answers again. Where the cluster wants it, its VMs move back once it has answered for a while."""
    if "back" not in host.rescue:
        _save(host, back=now.timestamp())
        _step(host, say(gettext_noop("It answers again")))
    if failover.behaviour(cluster, host.pk).failback and host.rescue.get("off") and host.maintenance:
        if now.timestamp() - host.rescue["back"] < STEADY.total_seconds():
            return
        _move_back(cluster, host)
    Loss.objects.filter(compute=host, ended=None).update(ended=now)
    Compute.objects.filter(pk=host.pk).update(rescue={})


def _move_back(cluster, host):
    """Removes the old copies, ends the maintenance and brings the VMs home that are in a group that wants it. What stands against it is left to an administrator."""
    from instances.models import LostStart

    from .jobs import brought_away, parallel_limit

    failed, user = [], _user()
    for row in LostStart.objects.filter(source=host, cleared_at=None).select_related("target"):
        try:
            lost.clear_copy(host, row)
        except libvirtError as error:
            failed.append(f"{row.name}: {error}")
        else:
            log.write("system", host.name, row.name, f"VM {row.name}: remove its old copy", True, uuid=row.uuid)
    if failed or user is None:
        logger.warning("The VMs of %s do not move back: %s", host.name, "; ".join(failed))
        message = say(gettext_noop("It answers again, but its old copies of VMs could not be removed. Remove them, then end its maintenance."))
        _step(host, message)
        return alert(say(gettext_noop("%(host)s is lost"), host=host.name), message, event="host.rescue", compute=host, path=reverse("host_failure", args=[host.pk]))
    wait = {failover.key(group) for group in failover.groups_of(cluster, host.pk) if not failover.does(cluster, group).failback}
    stay = {pk for pk, answer in focus.answers(focus.members(cluster), cluster).items() if answer.group in wait}
    moves = [move for move in brought_away(host) if move[0] not in stay]
    try:
        with transaction.atomic():  # out of maintenance, or no VM comes to it: both or neither
            Compute.objects.filter(pk=host.pk).update(maintenance_since=None)
            if moves:
                jobs.submit("host.bring_back", user, {"compute": host.pk, "moves": moves, "parallel": min(2, parallel_limit())}, f"home-{host.pk}-{int(host.rescue['back'])}")
    except (claims.Busy, OperationError, jobs.SubmissionConflict) as error:
        logger.warning("The VMs of %s could not be moved back: %s", host.name, error)
        return _step(host, say(gettext_noop("Its VMs could not be moved back by themselves. End its maintenance to bring them back.")))
    log.write("system", host.name, "-", f"Compute {host.name}: maintenance off, as it answers again", True)
    return _step(host, say(gettext_noop("Out of maintenance, and %(count)s VMs move back"), count=len(moves)))


def history(row):
    """[(when, a message or None, a job or None)] of a loss: what the panel did, and the jobs that started its VMs."""
    begun = Operation.objects.filter(kind="instance.start_elsewhere", params__source=row.compute_id, created_at__gte=row.began)
    if row.ended:
        begun = begun.filter(created_at__lte=row.ended)
    rows = [(datetime.fromtimestamp(at, timezone.get_current_timezone()), message, None) for at, message in row.steps]
    rows += [(op.finished_at or op.created_at, None, op) for op in begun]
    return sorted(rows, key=lambda one: one[0])


def hosts_of(cluster, hosts, followers, now):
    from power.models import HostPower

    gone = {host.pk: since for host in hosts if (since := lost.lost_since(host)) is not None}
    for host in hosts:
        if host.rescue and host.pk not in gone:
            back(cluster, host, now)
    if not gone or HostPower.objects.filter(compute__in=hosts).exclude(phase="").exists():  # a power cut has its own order (power.order)
        return False
    soon = False
    for host in hosts:
        since = gone.get(host.pk)
        if since is None or now - since < timedelta(minutes=failover.behaviour(cluster, host.pk).lost_after) or now - since > timedelta(minutes=failover.behaviour(cluster, host.pk).lost_after) + UNTIL or host.off_since or host.read_only or host.maintenance and not host.rescue.get("off"):
            continue
        ran = set(lost._ran(host))
        if vms := [vm for vm in followers if vm.compute_id == host.pk and vm.uuid in ran]:
            try:
                soon |= bool(follow(cluster, host, hosts, gone, vms, now))
            except No as error:
                _tell(host, error.message)
            except libvirtError as error:
                _tell(host, say(gettext_noop("%(host)s is lost, and its VMs could not be started elsewhere: %(error)s"), host=host.name, error=said(error)))
    return soon


# -- a VM that crashes -------------------------------------------------------

def stopped(state, reason):
    return state == VIR_DOMAIN_SHUTOFF and reason == VIR_DOMAIN_SHUTOFF_CRASHED


def failed_start(vm, state, reason):
    """Whether it is off since the panel moved it to start it again, and it did not start: the new host knows of no crash."""
    row = Operation.objects.filter(kind__in=KINDS, resource=claims.instance_key(vm.uuid)).exclude(state__in=Operation.ACTIVE).order_by("-created_at").first()
    return state == VIR_DOMAIN_SHUTOFF and reason != VIR_DOMAIN_SHUTOFF_SHUTDOWN and row is not None and row.state == Operation.FAILED and bool(row.intent.get("starting"))


def _target(vm):
    """The host with the most memory left that it can move to, or None."""
    from .apart import Apart
    from .reach import Reach

    peers, room = lost._others(None, vm.compute)
    where = failover.Where([*peers, vm.compute], Cluster.of(vm.compute))
    peers = [peer for peer in peers if peer.pk in where.of(vm)]
    near = where.of_first(vm)
    reach, apart = Reach(None), Apart.read()
    fits = [peer.pk for peer in peers if room[peer.pk] >= vm.info[1] and reach.refusal(vm, peer) is None and spare.takes(peer, vm.uuid, vm.info[1])] if vm.info else []
    return min(fits, key=lambda pk: (apart.clashes(vm.pk, pk), sum(pk not in pks for pks in near), -room[pk], pk), default=None)


def vms_of(cluster, hosts, crashing, now):
    from instances.utils import host_domain_states

    tick, before = int(now.timestamp()), cluster.restarts
    was = set(before.get("running", [])) if tick - before.get("at", 0) <= SEEN else set()
    crashes = {uuid: rows for uuid, times in before.get("crashes", {}).items() if (rows := [at for at in times if tick - at < WITHIN])}
    asked = [host for host in hosts if not host.maintenance and not host.read_only]
    open_, down = set(before.get("down", [])), []  # those the panel is starting again
    states, running, user = host_domain_states(asked), [], None
    for vm, answer in crashing:
        host = next((host for host in asked if host.pk == vm.compute_id), None)
        if host is None:
            continue
        domains = states[host.pk]
        _name, state, reason = domains.get(vm.uuid, (None, None, None)) if domains is not None else (None, None, None)
        if state is None or state in RUNS:  # not answered, or between two hosts: as it was
            running += [vm.uuid] if state or vm.uuid in was else []
            down += [vm.uuid] if state is None and vm.uuid in open_ else []
            continue
        if not (stopped(state, reason) and (vm.uuid in was or vm.uuid in open_) or vm.uuid in open_ and failed_start(vm, state, reason)):
            continue
        down.append(vm.uuid)
        if Operation.objects.filter(resource=claims.instance_key(vm.uuid), state__in=Operation.ACTIVE).exists():
            continue
        times = crashes.setdefault(vm.uuid, [])
        user = user or _user()
        if user is None:
            continue
        vm.compute = host
        if len(times) >= CRASHES:
            if len(times) == CRASHES:
                times.append(tick)  # told once
                alert(say(gettext_noop("%(vm)s keeps crashing"), vm=vm.name), say(gettext_noop(
                    "It was started again %(count)s times within an hour and crashed or did not start each time. The panel leaves it off now."), count=CRASHES),
                    event="vm.fault", vm=vm, path=f"/instances/{vm.pk}/")
            continue
        try:
            last = Operation.objects.filter(kind__in=KINDS, resource=claims.instance_key(vm.uuid)).order_by("-created_at").first() if times else None
            away = answer == Cluster.AWAY or answer == Cluster.HERE_FIRST and times
            # one that could not move, or not start there, starts where it is
            target = _target(vm) if away and not (last and last.kind == "instance.restart_elsewhere" and last.state == Operation.FAILED) else None
            kind, raw = ("instance.restart_elsewhere", {"instance": vm.pk, "source": host.pk, "target": target}) if target else ("instance.restart_here", {"instance": vm.pk})
            jobs.submit(kind, user, raw, f"crash-{vm.pk}-{tick}")
        except claims.Busy:
            continue
        except (libvirtError, jobs.SubmissionConflict) as error:
            logger.warning("%s was not started again after a crash: %s", vm.name, error)
        times.append(tick)
    Cluster.objects.filter(pk=cluster.pk).update(restarts={"at": tick, "running": sorted(running), "down": sorted(down), "crashes": crashes, "pulse": before.get("pulse", {})})


def refuse_stale(vm):
    """The job's own look, as it runs: whether the VM is still down by a crash, and still to be started again."""
    cluster = Cluster.of(vm.compute)
    if cluster is None or vm.pk not in {one.pk for one, _answer in focus.crashing(cluster, [vm.compute])}:
        raise OperationError(gettext_noop("The VM is no longer one to start again after a crash."))
    state, reason = vm.proxy.instance.state()[:2]
    if not stopped(state, reason) and not failed_start(vm, state, reason):
        raise OperationError(gettext_noop("The VM is no longer stopped by a crash."))


# -- the worker's task -------------------------------------------------------

def step_all():
    """Whether VMs wait for others to start before them."""
    now, soon = timezone.now(), False
    redundancy.tidy()
    for cluster in Cluster.objects.all():
        try:
            hosts = focus.members(cluster)
            if len(hosts) > 1:
                soon |= hosts_of(cluster, hosts, list(focus.restarted(hosts)), now)
            if crashing := focus.crashing(cluster, hosts):
                vms_of(cluster, hosts, crashing, now)
                frozen.look(cluster, hosts, crashing, now)
            elif cluster.restarts:
                Cluster.objects.filter(pk=cluster.pk).update(restarts={})
        except Exception:  # one cluster's does not keep another's VMs off
            logger.exception("starting VMs of cluster %s again failed", cluster.pk)
    return soon


def run():
    """In a thread of its own: hosts and BMCs are asked, one of them may be slow."""
    global _running
    if _running and _running.is_alive():
        return

    def work():
        try:
            for _round in range(ROUNDS):
                if not step_all():
                    break
                time.sleep(5)
        finally:
            close_old_connections()

    _running = threading.Thread(target=work, name="rescue", daemon=True)
    _running.start()
