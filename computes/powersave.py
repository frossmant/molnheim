"""Power saving: the VMs of a power saving group move together at its quiet times, or are shut down, and a host left without anything that has to run is shut
down. When the quiet time of what belongs on it is over, or the hosts that are on get too full, it is switched on through its BMC and its VMs come back. One
host at a time, one step at each pass of the worker, each step a job. What does not go as planned leaves the host on, or has it switched on, and is told."""
import logging
import threading
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dates import WEEKDAYS_ABBR
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from django.views.decorators.http import require_GET, require_http_methods
from libvirt import VIR_CONNECT_LIST_DOMAINS_INACTIVE, libvirtError

from admin.decorators import superuser_only
from logs import audit as log
from logs.audit import audit
from operations import claims, jobs
from operations.alerts import alert
from operations.models import Operation
from operations.utils import said, say, words
from vrtManager.util import ConnectionFailed, OperationError

from . import bmc, redundancy, spare
from .models import Cluster, Compute, HostRest, MaintenanceRound, PowerGroup, PowerSaving

logger = logging.getLogger(__name__)
LEFT = timedelta(minutes=90)  # a host is not shut down for less
AGAIN = timedelta(minutes=5)  # between two looks for a host to shut down
RETRY = timedelta(minutes=15)  # and between two tries to switch one on
SHORTEST = timedelta(minutes=30)  # nor a VM
PATIENCE = timedelta(minutes=20)  # for a guest to shut down
FILLED = 80  # percent of the memory of the hosts that stay on, at most, once the VMs are together
_running = None


class No(Exception):
    """Why a host is not shut down, as a message."""

    def __init__(self, text, **values):
        super().__init__(text)
        self.message = say(text, **values)


def address(cluster):
    """Where the cluster's power saving groups are."""
    return reverse("power_groups") + "?" + urlencode({"site": cluster.datacenter, "customer": cluster.customer, "cluster": cluster.name})


def _clock(text):
    hours, _sep, minutes = text.partition(":")
    return time(int(hours), int(minutes))


def quiet(row, day):  # row: a PowerGroup
    """When the quiet time that begins on the day begins and ends."""
    starts, ends = _clock(row.starts), _clock(row.ends)
    return timezone.make_aware(datetime.combine(day, starts)), timezone.make_aware(datetime.combine(day + timedelta(days=ends <= starts), ends))


def until(row, now):
    """When the quiet time that is now ends, or None outside it. A day chosen is the one it begins on."""
    here = timezone.localtime(now)
    for back in (0, 1):
        day = here.date() - timedelta(days=back)
        if str(day.weekday()) not in row.weekdays:
            continue
        begin, end = quiet(row, day)
        if begin <= now < end:
            return end
    return None


class Quiet:
    """The power saving groups of a cluster at a time: until when each is quiet."""

    def __init__(self, cluster, now):
        self.groups = list(PowerGroup.objects.filter(cluster=cluster).select_related("cluster", "owner"))
        self.ends = {group.pk: until(group, now) if group.enabled and not group.removed else None for group in self.groups}
        self.all = next((group for group in self.groups if group.everyone and not group.removed), None)
        self.by_pk = {group.pk: group for group in self.groups if not group.removed}

    def group(self, vm):
        return self.by_pk.get(vm.power_group_id) or self.all

    def move(self, vm):
        """Until when the VM may be on another host, or None: it has to run where it is."""
        group = self.group(vm)
        return self.ends[group.pk] if group and group.action == PowerGroup.MOVE else None

    @property
    def last(self):
        return max(filter(None, self.ends.values()), default=None)

    def off(self):
        """{uuid: its group} of the VMs that a group has shut down."""
        return {uuid: group for group in self.groups for uuid in group.resting.get("vms", {})}

    def host(self, vms, off):
        """Until when a host may be off whose VMs moved away, or were shut down by a group; one that has none is off as long as any group is quiet."""
        shut = [vm for vm in vms if vm.uuid in off]
        ends = [self.ends[off[vm.uuid].pk] for vm in shut] + [self.move(vm) for vm in vms if vm.uuid not in off]
        return min(ends) if ends and all(ends) else None if ends else self.last


def belongs(host, quiet_):
    """The VMs that a host in hand or asleep is to have again: those moved away, and its own that a group has shut down."""
    from instances.models import Instance

    from .jobs import brought_away

    off = quiet_.off()
    away = [pk for pk, _there in brought_away(host)] if host.maintenance else []
    return quiet_.host(list(Instance.objects.filter(Q(pk__in=away) | Q(compute=host, uuid__in=off))), off)


def _set(row, **fields):
    """Only these: an administrator may change the others meanwhile."""
    for name, value in fields.items():
        setattr(row, name, value)
    PowerSaving.objects.filter(pk=row.pk).update(**fields)


def _owner(row):
    """Who the jobs run as; to switch a host on, any administrator will do."""
    if row.owner and row.owner.is_active and row.owner.is_superuser:
        return row.owner
    return get_user_model().objects.filter(is_superuser=True, is_active=True).order_by("pk").first() if row.asleep or row.step else None


def _submit(row, what, host, kind, raw):
    """The job of the step, or none when there is nothing to do, and the step with it."""
    op = kind and jobs.submit(kind, _owner(row), raw, f"saving-{row.pk}-{host.pk}-{what}-{int(timezone.now().timestamp())}")
    _set(row, step={"host": host.pk, "what": what, "op": str(op.pk) if op else ""})
    return op


def _tell(row, host, message):
    _set(row, status=message)
    alert(say(gettext_noop("Power saving of %(cluster)s: look at %(host)s"), cluster=row.cluster.name, host=host.name), message,
          event="host.saving", compute=host, path=f"/computes/{host.pk}/")


# -- shutting one down -------------------------------------------------------

def fits(host, staying, moves, loads, sizes, held=()):
    """Refuses to fill the hosts that stay on, with [(memory, target)] coming to them; held: [(memory, host)] of the VMs that are off for the night and start there again."""
    after = {pk: loads[pk][0] for pk in staying}
    moves = [*moves, *held]
    for memory, target in moves:
        after[target] += memory
    if any(after[pk] > sizes[pk][0] * FILLED / 100 for pk in staying):
        raise No(gettext_noop("The other hosts would be too full with the VMs of %(host)s"), host=host.name)


def sleeper(row, host, others, fleet, quiet_):
    """The moves that empty the host; raises No when it stays on."""
    from instances.models import Instance, PowerSchedule

    from .lost import latest_xml
    from .patch_rounds import Stop, leave

    _computes, _hosts, instances, loads, _room, sizes = fleet
    if not bmc.known(host):
        raise No(gettext_noop("%(host)s has no BMC address: the panel could not switch it on again"), host=host.name)
    mine, off = [vm for vm in instances if vm.compute_id == host.pk], quiet_.off()
    if names := sorted(vm.name for vm in mine if vm.info and vm.info[0] != 5 and quiet_.move(vm) is None):
        raise No(gettext_noop("These VMs of %(host)s have no quiet time now: %(names)s"), host=host.name, names=", ".join(names[:5]))
    end = quiet_.host([vm for vm in mine if vm.uuid in off or vm.info and vm.info[0] != 5], off)
    if end is None or end - timezone.now() < LEFT:
        raise No(gettext_noop("The quiet time of the VMs of %(host)s is over in less than 90 minutes"), host=host.name)
    idle = [vm.pk for vm in mine if not vm.info or vm.info[0] == 5]
    if PowerSchedule.objects.filter(instance__in=idle, due__lte=end).exists():
        raise No(gettext_noop("A VM on %(host)s is to be started meanwhile"), host=host.name)
    if names := sorted(domain.name() for domain in host.proxy.wvm.listAllDomains(VIR_CONNECT_LIST_DOMAINS_INACTIVE) if domain.autostart() and domain.UUIDString() not in off):
        raise No(gettext_noop("%(host)s would start these VMs with it, which are shut off now: %(names)s"), host=host.name, names=", ".join(names[:5]))
    try:
        moves, stuck = leave(host, _owner(row))
    except Stop as error:
        refused = No("")
        refused.message = error.message
        raise refused from error
    if stuck:
        raise No(gettext_noop("These VMs of %(host)s cannot move: %(names)s"), host=host.name, names=", ".join(name for name, _why in stuck[:5]))
    memory = {vm.pk: vm.info[2] for vm in instances if vm.info}
    held = [(spare.memory(xml), vm.compute_id) for vm in Instance.objects.filter(uuid__in=off, compute__in=others) if (xml := latest_xml(vm))]
    fits(host, [other.pk for other in others], [(memory[vm], target) for vm, target in moves], loads, sizes, held)
    if spare.rooms(row.cluster, others):
        found = spare.read(others)
        if found is None:
            raise No(gettext_noop("Paused: a host is in maintenance, read-only or does not answer"))
        by_pk = {vm.pk: vm for vm in instances}
        for vm, target in moves:
            found[1][target][by_pk[vm].uuid] = by_pk[vm].info[1]
        if spare.tight(row.cluster, others, found):
            raise No(gettext_noop("With %(host)s off, its redundancy group would not have room for the VMs of another host"), host=host.name)
    if bmc.state(host) != bmc.ON:  # it answers, so it will take the word to switch on too
        raise No(gettext_noop("The BMC of %(host)s says that the host is off"), host=host.name)
    return moves


def choose(row, quiet_):
    """Puts the host with the least on it in maintenance and moves its VMs away, when one may go."""
    from computes.views import read_fleet

    from .jobs import parallel_limit

    fleet = read_fleet(cluster=row.cluster)
    members, hosts, _instances, loads, _room, _sizes = fleet
    awake = [host for host in members if host.pk not in row.asleep]
    if any(host.maintenance or host.read_only or host.pk not in hosts for host in awake) or MaintenanceRound.objects.filter(cluster=row.cluster).exists():
        raise No(gettext_noop("Paused: a host is in maintenance, read-only or does not answer"))
    ready = redundancy.recovery(row.cluster)  # a DR site is there for when the others are lost: its hosts stay on, and are not counted
    if sum(host.pk not in ready for host in awake) <= max(1, row.keep):
        return say(gettext_noop("As many hosts are on as shall stay on")) if row.asleep else say(gettext_noop("The cluster has no host to spare"))
    refused = None
    for host in sorted((host for host in awake if host.pk not in ready), key=lambda host: (loads[host.pk][0], host.name)):
        try:
            moves = sleeper(row, host, [other for other in awake if other is not host], fleet, quiet_)
        except (No, OperationError) as error:
            refused = refused or (error.message if isinstance(error, No) else said(error))
            continue
        with transaction.atomic():
            now = timezone.now()
            op = _submit(row, "leave", host, "host.bulk_migrate" if moves else None,
                         {"compute": host.pk, "parallel": min(2, parallel_limit()), "moves": moves, "maintenance": True})
            Compute.objects.filter(pk=host.pk).update(maintenance_since=op.created_at if op else now)
        log.write(_owner(row).username, host.name, "-", f"Compute {host.name}: maintenance on (power saving)", True)
        return say(gettext_noop("The VMs of %(host)s move away, then it is shut down"), host=host.name)
    return refused


# -- and on again ------------------------------------------------------------

def _back(row, host):
    """Out of maintenance, and its VMs come back."""
    from .jobs import brought_away, parallel_limit

    with transaction.atomic():
        moves = brought_away(host) if host.maintenance else []
        _submit(row, "back", host, "host.bring_back" if moves else None, {"compute": host.pk, "moves": moves, "parallel": min(2, parallel_limit())})
        Compute.objects.filter(pk=host.pk).update(maintenance_since=None)
        _set(row, asleep=[pk for pk in row.asleep if pk != host.pk])
        HostRest.objects.filter(compute=host, ended=None).update(ended=timezone.now())
    log.write(_owner(row).username, host.name, "-", f"Compute {host.name}: maintenance off (power saving)", True)


def follow(row, host, end):
    """What comes after the step whose job has ended; end: until when the host may be off."""
    what = row.step["what"]
    op = Operation.objects.filter(pk=row.step["op"]).first() if row.step["op"] else None
    done = op is None or op.state == Operation.SUCCEEDED
    if what == "leave":
        refused = None if done else say(gettext_noop("Not every VM of %(host)s could move, so it stays on: see the job"), host=host.name)
        if done and end:
            try:
                return _submit(row, "off", host, "host.power", {"compute": host.pk, "action": "off"})
            except OperationError as error:  # a VM was started on it meanwhile, for one
                refused = said(error)
        _back(row, host)
        _set(row, rest_until=end)
        if refused:
            _tell(row, host, refused)
    elif what == "off":
        if not HostRest.objects.filter(compute=host, ended=None).exists():
            HostRest.objects.create(compute=host, began=host.off_since or timezone.now(), watts=drew(host))
        _set(row, step={}, asleep=sorted({*row.asleep, host.pk}))  # also when it is not known to be off: it is switched on in the morning
        if not done:
            _set(row, rest_until=end)
            _tell(row, host, say(gettext_noop("%(host)s did not shut down as it was told: it is switched on again"), host=host.name))
    elif what == "on":
        if done:
            _back(row, host)
        else:
            _set(row, step={}, retry_at=timezone.now() + RETRY)
            _tell(row, host, say(gettext_noop("%(host)s could not be switched on. The panel tries again every 15 minutes."), host=host.name))
    else:
        _set(row, step={})
        if not done:
            _tell(row, host, say(gettext_noop("Not every VM came back to its host: see the job")))


def needed(row, members):
    """Why the hosts that are off are needed now, as a message, or None."""
    from .automation import pressure

    now = timezone.now()
    for host in members:
        if host.pk in row.asleep:
            if host.status is True:
                return say(gettext_noop("%(host)s was started by hand"), host=host.name)
        elif not host.maintenance:
            if host.status is not True:
                return say(gettext_noop("%(host)s does not answer"), host=host.name)
            if pressure(host, now) == "high":
                return say(gettext_noop("%(host)s is almost full"), host=host.name)
    awake = [host for host in members if host.pk not in row.asleep and not host.maintenance]
    if spare.tight(row.cluster, awake):
        return say(gettext_noop("A redundancy group needs the room of a host that is off"))
    return None


def advance(row):
    from computes.views import read_hosts

    now = timezone.now()
    quiet_ = Quiet(row.cluster, now)
    end = quiet_.last if row.enabled else None
    members = [host for host in Compute.objects.order_by("name").prefetch_related("tags") if row.cluster.contains(host)]
    everyone = {host.pk: host for host in Compute.objects.filter(pk__in=[*row.asleep, row.step.get("host", 0)])}
    if gone := [pk for pk in row.asleep if pk not in everyone or not everyone[pk].maintenance]:  # deleted, or an administrator took it over
        _set(row, asleep=[pk for pk in row.asleep if pk not in gone])
        HostRest.objects.filter(compute__in=gone, ended=None).update(ended=now)
    if row.step:
        if Operation.objects.filter(pk=row.step["op"] or None, state__in=Operation.ACTIVE).exists():
            return
        host = everyone.get(row.step["host"])
        return follow(row, host, belongs(host, quiet_) if end else None) if host else _set(row, step={})
    if row.asleep:
        if row.retry_at and row.retry_at > now:
            return
        read_hosts(members)
        resting = row.rest_until and row.rest_until > now
        over = [pk for pk in row.asleep if not end or belongs(everyone[pk], quiet_) is None]
        why = None if over or resting else needed(row, members)
        if over or resting or why:
            host = everyone[(over or row.asleep)[0]]
            try:
                _submit(row, "on", host, "host.power", {"compute": host.pk, "action": "on"})
            except OperationError as error:
                _set(row, retry_at=now + RETRY)
                return _tell(row, host, said(error))
            return _set(row, status=why or say(gettext_noop("%(host)s is switched on"), host=host.name), **({"rest_until": end} if why else {}))
    if not end or row.rest_until and row.rest_until > now or row.checked_at and now - row.checked_at < AGAIN:
        return
    _set(row, checked_at=now)
    if row.owner is None or _owner(row) != row.owner:
        raise No(gettext_noop("Who turned it on is no longer an active superuser: save it again"))
    _set(row, status=choose(row, quiet_))


# -- the VMs that are shut down ----------------------------------------------

def _known(group, uuid):
    from instances.models import Instance

    found = list(Instance.objects.filter(uuid=uuid, is_template=False).select_related("compute")[:2])
    return found[0] if len(found) == 1 and group.cluster.contains(found[0].compute) else None


def _power(group, vm, action):
    owner = group.owner if group.owner and group.owner.is_active and group.owner.is_superuser else get_user_model().objects.filter(
        is_superuser=True, is_active=True).order_by("pk").first()
    return str(jobs.submit(f"instance.{action}", owner, {"instance": vm.pk}, f"group-{group.pk}-{vm.pk}-{action}-{int(timezone.now().timestamp())}").pk)


def _look(group, vm, message):
    alert(say(gettext_noop("Power saving group %(group)s: look at %(vm)s"), group=group.name, vm=vm.name), message, event="host.saving", vm=vm, path=address(group.cluster))


def rest(group, end, now):
    """Shuts the VMs of the group down when its quiet time begins, those that run, and starts these again when it is over. One that was started by hand meanwhile
    is left alone, and one that does not shut down when asked runs on."""
    from instances.models import Instance

    state = {"until": "", "at": "", "vms": {}, **group.resting}
    vms, end = {uuid: dict(row) for uuid, row in state["vms"].items()}, end if group.action == PowerGroup.OFF else None
    if end and state["until"] != end.isoformat():
        if end - now < SHORTEST:
            return
        state.update(until=end.isoformat(), at=now.isoformat())
        for vm in Instance.objects.filter(power_group=group, is_template=False).select_related("compute"):
            if not group.cluster.contains(vm.compute) or vm.compute.read_only or vm.compute.status is not True or vm.uuid in vms:
                continue
            try:
                if vm.proxy.get_status() == 1:
                    vms[vm.uuid] = {"is": "asked", "tries": 0, "op": _power(group, vm, "shutdown")}
            except (claims.Busy, OperationError, libvirtError) as error:  # a backup of it runs, for one
                _look(group, vm, said(error))
    for uuid, row in list(vms.items()):
        vm = _known(group, uuid)
        if vm is None:
            del vms[uuid]
            continue
        if vm.compute.maintenance or vm.compute.off_since or vm.compute.status is not True or row["op"] and Operation.objects.filter(pk=row["op"], state__in=Operation.ACTIVE).exists():
            continue  # its host is switched on first
        try:
            off = vm.proxy.get_status() == 5
        except (libvirtError, OperationError):
            continue
        if end:
            if off:
                row["is"] = "off"
            elif row["is"] == "off":
                del vms[uuid]  # started by hand
            elif now - datetime.fromisoformat(state["at"]) > PATIENCE:
                del vms[uuid]
                _look(group, vm, say(gettext_noop("It did not shut down within 20 minutes when it was asked, and runs on.")))
        elif not off:
            if row["is"] != "asked" or now - datetime.fromisoformat(state["at"]) > PATIENCE:
                del vms[uuid]
        elif row["tries"] >= 3:
            del vms[uuid]
            _look(group, vm, say(gettext_noop("It could not be started again after its quiet time: see the jobs")))
        else:
            try:
                vms[uuid] = {"is": "starting", "tries": row["tries"] + 1, "op": _power(group, vm, "start")}
            except claims.Busy:
                continue
            except OperationError as error:
                del vms[uuid]
                _look(group, vm, said(error))
    state["vms"] = vms
    if state != group.resting and (vms or group.resting or end):
        group.resting = state
        PowerGroup.objects.filter(pk=group.pk).update(resting=state)
    if group.removed and not vms:
        group.delete()


def rest_all():
    now = timezone.now()
    for group in PowerGroup.objects.filter(Q(action=PowerGroup.OFF) | ~Q(resting={}) | Q(removed=True)).select_related("cluster", "owner"):
        try:
            rest(group, until(group, now) if group.enabled and not group.removed else None, now)
        except Exception:  # one group's does not keep another's VMs off
            logger.exception("power saving group %s failed", group.pk)


def step_all():
    rest_all()
    groups = PowerGroup.objects.filter(enabled=True, removed=False).values("cluster")
    for row in PowerSaving.objects.filter(Q(enabled=True, cluster__in=groups) | ~Q(asleep=[]) | ~Q(step={})).select_related("cluster", "owner"):
        try:
            advance(row)
        except (claims.Busy, ConnectionFailed):
            continue  # at the next pass
        except No as error:
            _set(row, status=error.message)
        except (OperationError, libvirtError, ValueError, jobs.SubmissionConflict) as error:
            _set(row, status=said(error))
        except Exception:  # one cluster's does not keep another's hosts off
            logger.exception("power saving of cluster %s failed", row.cluster_id)


def run():
    """The worker's periodic task, in a thread of its own: hosts and BMCs are asked, one of them may be slow."""
    global _running
    if _running and _running.is_alive() or not (PowerSaving.objects.exists() or PowerGroup.objects.exists()):
        return

    def work():
        try:
            step_all()
        except Exception:
            logger.exception("power saving failed")
        finally:
            close_old_connections()

    _running = threading.Thread(target=work, name="power-saving", daemon=True)
    _running.start()


def resting(host):
    """What a host that power saving switched off is told to be, or None for another."""
    row = next((row for row in PowerSaving.objects.exclude(asleep=[]) if host.pk in row.asleep), None)
    if row is None:
        return None
    now = timezone.now()
    end = belongs(host, Quiet(row.cluster, now)) if row.enabled and not (row.rest_until and row.rest_until > now) else None
    return _("Off to save power, until %(time)s") % {"time": f"{timezone.localtime(end):%H:%M}"} if end else _("Being switched on")


# -- what it saves -----------------------------------------------------------

def drew(host):
    """The watts the host drew on the mean of the last day, as its sensors told; 0 when they do not."""
    from instances.models import HostSample

    seen = []
    for hardware in HostSample.objects.filter(compute=host, online=True, at__gte=timezone.now() - timedelta(days=1)).values_list("hardware", flat=True):
        # a power supply's own reading, or the board's of all: the largest is the whole
        found = [row["value"] for row in (hardware or {}).get("readings", []) if row.get("unit") == "W" and row.get("value")]
        if found:
            seen.append(max(found))
    return round(sum(seen) / len(seen)) if seen else 0


def saved(row, hosts, since):
    """{hours, kwh, cost, known} of the hosts' times off since then; known: whether the watts of each are."""
    now, hours, energy, known = timezone.now(), 0, 0, True
    for rest in HostRest.objects.filter(compute__in=hosts).filter(Q(ended=None) | Q(ended__gt=since)):
        time_off = max(0, ((rest.ended or now) - max(rest.began, since)).total_seconds() / 3600)
        watts = rest.watts or row.watts
        hours, energy, known = hours + time_off, energy + time_off * watts / 1000, known and bool(watts)
    return {"hours": round(hours), "kwh": round(energy), "cost": energy * float(row.kwh_price), "known": known}


# -- the pages ---------------------------------------------------------------

DAY = 24 * 60


def bars(group):
    """[(where it begins, how long)] of the quiet time on a day's 24 hours, in percent."""
    begin, end = (clock.hour * 60 + clock.minute for clock in (_clock(group.starts), _clock(group.ends)))
    parts = [(begin, end)] if begin < end else [(0, end), (begin, DAY)]
    return [(round(100 * a / DAY, 2), round(100 * (b - a) / DAY, 2)) for a, b in parts if b > a]


def _members(cluster):
    return [host for host in Compute.objects.order_by("name").prefetch_related("tags") if cluster.contains(host)]


def _dressed(group, quiet_=None):
    """The group with what a page draws of it."""
    group.days = [(str(day), WEEKDAYS_ABBR[day], str(day) in group.weekdays) for day in range(7)]
    group.bars, group.quiet_until = bars(group), quiet_ and quiet_.ends.get(group.pk)
    return group


@superuser_only
@require_GET
def page(request):
    from instances.models import Instance, UsagePrice

    from . import inventory as fleet_tree

    navigation = fleet_tree.tree(request, list(Compute.objects.all()))
    if not navigation.get("active_cluster"):
        raise Http404
    cluster = Cluster.objects.get(pk=navigation["active_cluster"])
    members, now = _members(cluster), timezone.now()
    row, quiet_ = PowerSaving.objects.filter(cluster=cluster).first() or PowerSaving(cluster=cluster), Quiet(cluster, now)
    off, inside, free = quiet_.off(), {}, []
    for vm in Instance.objects.filter(compute__in=members, is_template=False).select_related("compute").order_by("name"):
        vm.shut, group = vm.uuid in off, quiet_.group(vm)
        if group:
            inside.setdefault(group.pk, []).append(vm)
        else:
            free.append(vm)
    groups = [_dressed(group, quiet_) for group in quiet_.groups if not group.removed]
    for group in groups:
        group.inside = inside.get(group.pk, [])
    first = timezone.localtime().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    here = timezone.localtime(now)
    return render(request, "computes/power_groups.html", {
        **navigation, "cluster": cluster, "groups": groups, "free": free, "saving": row, "members": members, "now_at": round(100 * (here.hour * 60 + here.minute) / DAY, 2),
        "moving": any(group.action == PowerGroup.MOVE for group in groups), "saving_month": saved(row, members, first), "saving_year": saved(row, members, now - timedelta(days=365)),
        "saving_currency": UsagePrice.objects.values_list("currency", flat=True).first() or "", "saving_status": words(row.status) if row.status else "",
        "saving_off": [host for host in members if host.pk in row.asleep], "saving_no_bmc": [host for host in members if not bmc.known(host)]})


def _asked(request, cluster, group):
    """Fills the group with what the form has; raises ValueError with what is wrong. The VMs chosen for it."""
    from instances.models import Instance

    group.name, group.action = " ".join(request.POST.get("name", "").split())[:40], request.POST.get("action", "")
    group.enabled, group.everyone = request.POST.get("enabled") == "on", request.POST.get("vms") == "all"
    group.weekdays = "".join(sorted(day for day in set(request.POST.getlist("day")) if day in tuple("0123456")))
    chosen = list(Instance.objects.filter(pk__in=[pk for pk in request.POST.getlist("vm") if pk.isdecimal() and len(pk) <= 18], compute__in=_members(cluster), is_template=False))
    group.chosen = {vm.pk for vm in chosen}
    if group.action not in dict(PowerGroup.ACTIONS):
        group.action = PowerGroup.MOVE
        raise ValueError(_("Choose what the VMs do at the quiet time."))
    if group.action == PowerGroup.OFF:
        group.everyone = False
    try:
        for name in ("starts", "ends"):
            setattr(group, name, _clock(request.POST.get(name, "")).strftime("%H:%M"))
    except ValueError:
        raise ValueError(_("Choose when the quiet time begins and ends.")) from None
    if not group.name:
        raise ValueError(_("Give the group a name."))
    others = PowerGroup.objects.filter(cluster=cluster, removed=False).exclude(pk=group.pk)
    if any(other.name.casefold() == group.name.casefold() for other in others):
        raise ValueError(_("The cluster has a power saving group with this name."))
    if group.starts == group.ends or not group.weekdays:
        raise ValueError(_("Choose a day and two different times."))
    if group.everyone and (other := others.filter(everyone=True).first()):
        raise ValueError(_("All VMs are in %(group)s already. Choose the VMs of this group.") % {"group": other.name})
    return [] if group.everyone else chosen


@superuser_only
@require_http_methods(["GET", "POST"])
def edit(request, pk):
    """A power saving group, made or changed at the side of the page."""
    from instances.models import Instance

    cluster, key = get_object_or_404(Cluster, pk=pk), request.GET.get("group", "")
    group = get_object_or_404(PowerGroup, pk=key if key.isdecimal() and len(key) <= 18 else 0, cluster=cluster, removed=False) if key else PowerGroup(cluster=cluster)
    wrong, was, group.chosen = "", group.name, set(Instance.objects.filter(power_group=group).values_list("pk", flat=True)) if group.pk else set()
    if request.method == "POST" and "delete" in request.POST and group.pk:
        with audit(request, None, f"Cluster {cluster}", f"delete power saving group {group.name}"), transaction.atomic():
            Instance.objects.filter(power_group=group).update(power_group=None)
            PowerGroup.objects.filter(pk=group.pk).update(removed=True, enabled=False)  # the worker starts what it has shut down, and deletes it
        messages.success(request, _("The power saving group is removed. What it has shut down is started again."))
        return redirect(address(cluster))
    if request.method == "POST":
        try:
            chosen = _asked(request, cluster, group)
            said_ = f"{group.get_action_display()}, {group.starts} to {group.ends}, days {group.weekdays}, {'all VMs' if group.everyone else ', '.join(sorted(vm.name for vm in chosen)) or 'no VM'}"
            with audit(request, None, f"Cluster {cluster}", f"power saving group {group.name}{'' if group.enabled else ' (off)'}: {said_}"), transaction.atomic():
                group.owner = request.user
                if group.pk:
                    group.save(update_fields=["name", "action", "enabled", "owner", "starts", "ends", "weekdays", "everyone"])
                else:
                    group.save()
                Instance.objects.filter(power_group=group).exclude(pk__in=[vm.pk for vm in chosen]).update(power_group=None)
                Instance.objects.filter(pk__in=[vm.pk for vm in chosen]).update(power_group=group)
                row, _made = PowerSaving.objects.get_or_create(cluster=cluster, defaults={"owner": request.user})
                PowerSaving.objects.filter(pk=row.pk).update(owner=request.user, status=[], checked_at=None, rest_until=None)
        except ValueError as error:
            wrong = str(error)
        else:
            messages.success(request, _("Power saving group saved."))
            return redirect(address(cluster))
    hosts = _members(cluster)
    for host in hosts:
        host.guests = list(Instance.objects.filter(compute=host, is_template=False).select_related("power_group").order_by("name"))
        for vm in host.guests:
            vm.chosen, vm.elsewhere_in = vm.pk in group.chosen, vm.power_group if vm.power_group_id not in (None, group.pk) and not vm.power_group.removed else None
    return render(request, "computes/power_group.html", {"cluster": cluster, "group": _dressed(group), "was": was, "hosts": hosts, "wrong": wrong, "alone": len(hosts) < 2})


@superuser_only
@require_http_methods(["GET", "POST"])
def save(request, cluster_id):
    """What holds for the hosts, whichever groups there are."""
    from instances.models import UsagePrice

    cluster = get_object_or_404(Cluster, pk=cluster_id)
    row, back = PowerSaving.objects.filter(cluster=cluster).first() or PowerSaving(cluster=cluster), redirect(address(cluster))
    if "wake" in request.POST and row.pk:
        with audit(request, None, f"Cluster {cluster}", "power saving: switch its hosts on"):
            now = timezone.now()
            PowerSaving.objects.filter(pk=row.pk).update(rest_until=Quiet(cluster, now).last or now + timedelta(hours=1), retry_at=None)
        messages.success(request, _("The hosts are switched on, one after another, and stay on until the next quiet time."))
        return back
    wrong = ""
    if request.method == "POST":
        values = {"enabled": request.POST.get("enabled") == "on"}
        try:
            values["keep"] = int(request.POST.get("keep", ""))
            values["watts"] = int(request.POST.get("watts") or 0)
            values["kwh_price"] = Decimal(request.POST.get("kwh_price") or 0).quantize(Decimal("0.0001"))
            if not 1 <= values["keep"] <= 99 or not 0 <= values["watts"] <= 100000 or not 0 <= values["kwh_price"] < 10000:
                raise ValueError
        except (ValueError, InvalidOperation):
            wrong = _("Give how many hosts stay on, 1 to 99.")
            row.enabled, row.keep = values["enabled"], request.POST.get("keep", "")
        else:
            with audit(request, None, f"Cluster {cluster}", f"power saving: empty hosts are {'shut down' if values['enabled'] else 'left on'}, at least {values['keep']} on"):
                PowerSaving.objects.update_or_create(cluster=cluster, defaults={**values, "owner": request.user, "status": [], "checked_at": None, "rest_until": None})
            messages.success(request, _("Power saving saved."))
            return back
    members = _members(cluster)
    return render(request, "computes/power_saving.html", {
        "cluster": cluster, "saving": row, "wrong": wrong, "saving_currency": UsagePrice.objects.values_list("currency", flat=True).first() or "",
        "saving_no_bmc": [host for host in members if not bmc.known(host)]})


def shut(vm):
    """(its group, until when) of a VM that its power saving group has shut down, else None."""
    group = next((group for group in PowerGroup.objects.exclude(resting={}) if vm.uuid in group.resting.get("vms", {})), None)
    return group and (group, until(group, timezone.now()) if group.enabled and not group.removed else None)
