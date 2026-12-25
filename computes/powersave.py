"""Power saving: at quiet times the VMs of a cluster move together, and a host left without any is shut down; when the time is over, or the hosts that
are on get too full, it is switched on through its BMC and its VMs come back. One host at a time, one step at each pass of the worker, each step a
job. What does not go as planned leaves the host on, or has it switched on, and is told."""
import logging
import threading
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db import close_old_connections, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.dates import WEEKDAYS_ABBR
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from django.views.decorators.http import require_POST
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
from .models import Cluster, Compute, HostRest, MaintenanceRound, PowerSaving

logger = logging.getLogger(__name__)
LEFT = timedelta(minutes=90)  # a host is not shut down for less
AGAIN = timedelta(minutes=5)  # between two looks for a host to shut down
RETRY = timedelta(minutes=15)  # and between two tries to switch one on
FILLED = 80  # percent of the memory of the hosts that stay on, at most, once the VMs are together
_running = None


class No(Exception):
    """Why a host is not shut down, as a message."""

    def __init__(self, text, **values):
        super().__init__(text)
        self.message = say(text, **values)


def _clock(text):
    hours, _sep, minutes = text.partition(":")
    return time(int(hours), int(minutes))


def quiet(row, day):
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

def fits(host, staying, moves, loads, sizes):
    """Refuses to fill the hosts that stay on, with [(memory, target)] coming to them."""
    after = {pk: loads[pk][0] for pk in staying}
    for memory, target in moves:
        after[target] += memory
    if any(after[pk] > sizes[pk][0] * FILLED / 100 for pk in staying):
        raise No(gettext_noop("The other hosts would be too full with the VMs of %(host)s"), host=host.name)


def sleeper(row, host, others, fleet, end):
    """The moves that empty the host; raises No when it stays on."""
    from instances.models import PowerSchedule

    from .patch_rounds import Stop, leave

    _computes, _hosts, instances, loads, _room, sizes = fleet
    if not bmc.known(host):
        raise No(gettext_noop("%(host)s has no BMC address: the panel could not switch it on again"), host=host.name)
    idle = [vm.pk for vm in instances if vm.compute_id == host.pk and (not vm.info or vm.info[0] == 5)]
    if PowerSchedule.objects.filter(instance__in=idle, due__lte=end).exists():
        raise No(gettext_noop("A VM on %(host)s is to be started meanwhile"), host=host.name)
    if names := sorted(domain.name() for domain in host.proxy.wvm.listAllDomains(VIR_CONNECT_LIST_DOMAINS_INACTIVE) if domain.autostart()):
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
    fits(host, [other.pk for other in others], [(memory[vm], target) for vm, target in moves], loads, sizes)
    if row.cluster.goal == Cluster.ALL:
        found = spare.read(others)
        if found is None:
            raise No(gettext_noop("Paused: a host is in maintenance, read-only or does not answer"))
        by_pk = {vm.pk: vm for vm in instances}
        for vm, target in moves:
            found[1][target][by_pk[vm].uuid] = by_pk[vm].info[1]
        if spare.short(*found, spare.Rules(others)):
            raise No(gettext_noop("With %(host)s off, high availability would not have room for the VMs of another host"), host=host.name)
    if bmc.state(host) != bmc.ON:  # it answers, so it will take the word to switch on too
        raise No(gettext_noop("The BMC of %(host)s says that the host is off"), host=host.name)
    return moves


def choose(row, end):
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
            moves = sleeper(row, host, [other for other in awake if other is not host], fleet, end)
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
    """What comes after the step whose job has ended."""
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
    if row.cluster.goal == Cluster.ALL and spare.lacking(awake):
        return say(gettext_noop("High availability needs the room of a host that is off"))
    return None


def advance(row):
    from computes.views import read_hosts

    now = timezone.now()
    end = until(row, now) if row.enabled else None
    members = [host for host in Compute.objects.order_by("name").prefetch_related("tags") if row.cluster.contains(host)]
    everyone = {host.pk: host for host in Compute.objects.filter(pk__in=[*row.asleep, row.step.get("host", 0)])}
    if gone := [pk for pk in row.asleep if pk not in everyone or not everyone[pk].maintenance]:  # deleted, or an administrator took it over
        _set(row, asleep=[pk for pk in row.asleep if pk not in gone])
        HostRest.objects.filter(compute__in=gone, ended=None).update(ended=now)
    if row.step:
        if Operation.objects.filter(pk=row.step["op"] or None, state__in=Operation.ACTIVE).exists():
            return
        host = everyone.get(row.step["host"])
        return follow(row, host, end) if host else _set(row, step={})
    if row.asleep:
        if row.retry_at and row.retry_at > now:
            return
        read_hosts(members)
        resting = row.rest_until and row.rest_until > now
        why = None if not end or resting else needed(row, members)
        if not end or resting or why:
            host = everyone[row.asleep[0]]
            try:
                _submit(row, "on", host, "host.power", {"compute": host.pk, "action": "on"})
            except OperationError as error:
                _set(row, retry_at=now + RETRY)
                return _tell(row, host, said(error))
            return _set(row, status=why or say(gettext_noop("%(host)s is switched on"), host=host.name), **({"rest_until": end} if why else {}))
    if not end or row.rest_until and row.rest_until > now or end - now < LEFT or row.checked_at and now - row.checked_at < AGAIN:
        return
    _set(row, checked_at=now)
    if row.owner is None or _owner(row) != row.owner:
        raise No(gettext_noop("Who turned it on is no longer an active superuser: save it again"))
    _set(row, status=choose(row, end))


def step_all():
    for row in PowerSaving.objects.filter(Q(enabled=True) | ~Q(asleep=[]) | ~Q(step={})).select_related("cluster", "owner"):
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
    if _running and _running.is_alive() or not PowerSaving.objects.exists():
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
    end = until(row, now) if row.enabled and not (row.rest_until and row.rest_until > now) else None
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


# -- the settings ------------------------------------------------------------

def section(cluster):
    """What the cluster's Balance page shows of it."""
    from instances.models import UsagePrice

    row = PowerSaving.objects.filter(cluster=cluster).first() or PowerSaving(cluster=cluster)
    members = [host for host in Compute.objects.order_by("name").prefetch_related("tags") if cluster.contains(host)]
    first = timezone.localtime().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return {"saving": row, "saving_month": saved(row, members, first), "saving_year": saved(row, members, timezone.now() - timedelta(days=365)),
            "saving_currency": UsagePrice.objects.values_list("currency", flat=True).first() or "", "saving_status": words(row.status) if row.status else "", "saving_off": [host for host in members if host.pk in row.asleep],
            "saving_days": [(str(day), WEEKDAYS_ABBR[day], str(day) in row.weekdays) for day in range(7)],
            "saving_no_bmc": [host for host in members if not bmc.known(host)], "saving_hosts": len(members)}


@superuser_only
@require_POST
def save(request, cluster_id):
    cluster = get_object_or_404(Cluster, pk=cluster_id)
    back = redirect(reverse("balance") + "?" + urlencode({"site": cluster.datacenter, "customer": cluster.customer, "cluster": cluster.name}) + "#power-saving")
    if "wake" in request.POST:
        row = get_object_or_404(PowerSaving, cluster=cluster)
        with audit(request, None, f"Cluster {cluster}", "power saving: switch its hosts on"):
            now = timezone.now()
            PowerSaving.objects.filter(pk=row.pk).update(rest_until=until(row, now) or now + timedelta(hours=1), retry_at=None)
        messages.success(request, _("The hosts are switched on, one after another, and stay on until the next quiet time."))
        return back
    values = {"enabled": request.POST.get("enabled") == "on", "weekdays": "".join(sorted(day for day in set(request.POST.getlist("day")) if day in tuple("0123456")))}
    try:
        for name in ("starts", "ends"):
            values[name] = _clock(request.POST.get(name, "")).strftime("%H:%M")
        values["keep"] = int(request.POST.get("keep", ""))
        values["watts"] = int(request.POST.get("watts") or 0)
        values["kwh_price"] = Decimal(request.POST.get("kwh_price") or 0).quantize(Decimal("0.0001"))
        if values["starts"] == values["ends"] or not 1 <= values["keep"] <= 99 or not values["weekdays"] or not 0 <= values["watts"] <= 100000 or not 0 <= values["kwh_price"] < 10000:
            raise ValueError
    except (ValueError, InvalidOperation):
        messages.error(request, _("Choose a day, two different times, and how many hosts stay on"))
        return back
    action = f"power saving {'on' if values['enabled'] else 'off'}, {values['starts']} to {values['ends']}, days {values['weekdays']}, at least {values['keep']} on"
    with audit(request, None, f"Cluster {cluster}", action):
        PowerSaving.objects.update_or_create(cluster=cluster, defaults={**values, "owner": request.user, "status": [], "checked_at": None, "rest_until": None})
    messages.success(request, _("Power saving saved."))
    return back
