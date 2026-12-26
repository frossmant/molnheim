"""Power saving groups: VMs of a cluster that are shut down when their quiet time begins, and started again when it is over. Nothing is forced, a VM that was
off before stays off, and one that is started by hand meanwhile is left alone. Hosts are not touched."""
import logging
import threading
from datetime import datetime, time, timedelta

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
from libvirt import libvirtError

from admin.decorators import superuser_only
from logs.audit import audit
from operations import claims, jobs
from operations.alerts import alert
from operations.models import Operation
from operations.utils import said, say
from vrtManager.util import OperationError

from instances import chosen

from .models import Cluster, Compute, PowerGroup

logger = logging.getLogger(__name__)
SHORTEST = timedelta(minutes=30)  # a VM is not shut down for less
PATIENCE = timedelta(minutes=20)  # for a guest to shut down
LATE = timedelta(hours=1)  # after the quiet time: later, whether a VM is still wanted on another host is for an administrator to say
# what became of a VM in the quiet time that was last: asked to shut down, off, started again, or one of these
ENDS = {"stayed": gettext_noop("did not shut down"), "hand": gettext_noop("was started by hand"), "lost": gettext_noop("could not be started again"),
        "away": gettext_noop("was left alone, its host did not answer"),
        "busy": gettext_noop("could not be shut down, something else was going on")}
_running = None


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
    vms, night = {uuid: dict(row) for uuid, row in state["vms"].items()}, dict(state.get("night", {}))
    if end and state["until"] != end.isoformat():
        if end - now < SHORTEST:
            return
        state.update(until=end.isoformat(), at=now.isoformat())
        night = {uuid: "off" for uuid in vms}
        for vm in Instance.objects.filter(power_group=group, is_template=False).select_related("compute"):
            if not group.cluster.contains(vm.compute) or vm.compute.read_only or vm.uuid in vms:
                continue
            if vm.compute.status is not True:
                night[vm.uuid] = "away"
                continue
            try:
                if vm.proxy.get_status() == 1:
                    vms[vm.uuid] = {"is": "asked", "tries": 0, "op": _power(group, vm, "shutdown")}
                    night[vm.uuid] = "asked"
                else:
                    night[vm.uuid] = "idle"
            except (claims.Busy, OperationError, libvirtError) as error:  # a backup of it runs, for one
                night[vm.uuid] = "busy"
                _look(group, vm, said(error))
    for uuid, row in list(vms.items()):
        vm = _known(group, uuid)
        if vm is None:
            del vms[uuid]
            night.pop(uuid, None)
            continue
        if vm.compute.maintenance or vm.compute.off_since or vm.compute.status is not True or row["op"] and Operation.objects.filter(pk=row["op"], state__in=Operation.ACTIVE).exists():
            continue  # its host is back first
        try:
            off = vm.proxy.get_status() == 5
        except (libvirtError, OperationError):
            continue
        if end:
            if off:
                row["is"] = night[uuid] = "off"
            elif row["is"] == "off":
                del vms[uuid]
                night[uuid] = "hand"
            elif now - datetime.fromisoformat(state["at"]) > PATIENCE:
                del vms[uuid]
                night[uuid] = "stayed"
                _look(group, vm, say(gettext_noop("It did not shut down within 20 minutes when it was asked, and runs on.")))
        elif not off:
            if row["is"] != "asked" or now - datetime.fromisoformat(state["at"]) > PATIENCE:
                night[uuid] = "stayed" if row["is"] == "asked" else "started"
                del vms[uuid]
        elif row["tries"] >= 3:
            del vms[uuid]
            night[uuid] = "lost"
            _look(group, vm, say(gettext_noop("It could not be started again after its quiet time: see the jobs")))
        else:
            try:
                vms[uuid] = {"is": "starting", "tries": row["tries"] + 1, "op": _power(group, vm, "start")}
            except claims.Busy:
                continue
            except OperationError as error:
                del vms[uuid]
                night[uuid] = "lost"
                _look(group, vm, said(error))
    state.update(vms=vms, night=night)
    if state != group.resting and (vms or group.resting or end):
        group.resting = state
        PowerGroup.objects.filter(pk=group.pk).update(resting=state)
    if group.removed and not vms:
        group.delete()


def due(host, now):
    """The uuids of the host's VMs that a group shut down and that are to run again: its quiet time is over since an hour at most. When the host was lost
    meanwhile, they are started on another one as those that ran on it (computes.rescue)."""
    from instances.models import Instance

    found = set()
    for group in PowerGroup.objects.exclude(resting={}):
        if group.resting.get("vms") and not (group.enabled and not group.removed and until(group, now)):
            end = datetime.fromisoformat(group.resting["until"]) if group.enabled and not group.removed else now
            if now - end <= LATE:
                found |= set(group.resting["vms"])
    return set(Instance.objects.filter(compute=host, uuid__in=found).values_list("uuid", flat=True)) if found else found


def step_all():
    now = timezone.now()
    sync()
    for group in PowerGroup.objects.filter(Q(enabled=True) | ~Q(resting={}) | Q(removed=True)).select_related("cluster", "owner"):
        try:
            rest(group, until(group, now) if group.enabled and not group.removed else None, now)
        except Exception:  # one group's does not keep another's VMs off
            logger.exception("power saving group %s failed", group.pk)


def run():
    """The worker's periodic task, in a thread of its own: hosts are asked, one of them may be slow."""
    global _running
    if _running and _running.is_alive() or not PowerGroup.objects.exists():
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


# -- the pages ---------------------------------------------------------------

DAY = 24 * 60


def bars(group):
    """[(where it begins, how long)] of the quiet time on a day's 24 hours, in percent."""
    begin, end = (clock.hour * 60 + clock.minute for clock in (_clock(group.starts), _clock(group.ends)))
    parts = [(begin, end)] if begin < end else [(0, end), (begin, DAY)]
    return [(round(100 * a / DAY, 2), round(100 * (b - a) / DAY, 2)) for a, b in parts if b > a]


def _members(cluster):
    return [host for host in Compute.objects.order_by("name").prefetch_related("tags") if cluster.contains(host)]


def _dressed(group):
    """The group with what a page draws of it."""
    group.days = [(str(day), WEEKDAYS_ABBR[day], str(day) in group.weekdays) for day in range(7)]
    group.bars = bars(group)
    return group


def story(group, names):
    """What became of the group's VMs in its quiet time, the one that is now or the last: {at, all: how many were on, idle: how many were not, off: how many are or were shut down, back: how many
    of them run again, odd: [(VM, what is to be told of it)]}, or None. names: {uuid: VM} of the cluster."""
    night = {uuid: end for uuid, end in group.resting.get("night", {}).items() if uuid in names}
    if not night:
        return None
    idle = list(night.values()).count("idle")
    ends = [end for end in night.values() if end != "idle"]
    return {"at": datetime.fromisoformat(group.resting["at"]), "all": len(ends), "idle": idle, "back": ends.count("started"),
            "off": len([end for end in ends if end in ("off", "started", "hand", "lost")]), "now": ends.count("off"),
            "odd": sorted(((names[uuid], _(ENDS[end])) for uuid, end in night.items() if end in ENDS), key=lambda row: row[0].name)}


def closing(vms):
    """{the VM's key: (its group, until when it is quiet, or None)} of those of these VMs that a group has shut down."""
    now, off = timezone.now(), {uuid: group for group in PowerGroup.objects.exclude(resting={}).select_related("cluster") for uuid in group.resting.get("vms", {})}
    return {vm.pk: (off[vm.uuid], until(off[vm.uuid], now) if off[vm.uuid].enabled and not off[vm.uuid].removed else None) for vm in vms if vm.uuid in off} if off else {}


def told(row):
    """A value of closing, in words."""
    return _("Power saving until %(time)s") % {"time": f"{timezone.localtime(row[1]):%H:%M}"} if row[1] else _("Starts again soon")


def astray():
    """The VMs with a power saving group of a cluster that they are not in: it does not shut them down."""
    from instances.models import Instance

    return [vm for vm in Instance.objects.filter(is_template=False, power_group__removed=False).select_related("compute", "power_group__cluster").order_by("name")
            if not vm.power_group.cluster.contains(vm.compute)]


def groups_of(cluster):
    return list(PowerGroup.objects.filter(cluster=cluster, removed=False)) if cluster else []


def by_hand(cluster):
    """The groups that a VM is put in one by one: the others choose theirs themselves."""
    return [group for group in groups_of(cluster) if chosen.scope_of(group) == "instances"]


def sync():
    """Gives the groups that choose their VMs by a VM group, a tag or a host those they are for now. A VM that was put in another group by hand
    stays there, and one that two of them choose is in the older."""
    from instances.models import Instance

    groups = [group for group in PowerGroup.objects.filter(removed=False).select_related("cluster").order_by("pk") if chosen.scope_of(group) != "instances"]
    if not groups:
        return
    taken = set(Instance.objects.filter(power_group__removed=False).exclude(power_group__in=groups).values_list("pk", flat=True))
    for group in groups:
        wanted = {vm.pk for vm in chosen.vms_of(group).select_related("compute") if group.cluster.contains(vm.compute)} - taken
        taken |= wanted
        Instance.objects.filter(power_group=group).exclude(pk__in=wanted).update(power_group=None)
        Instance.objects.filter(pk__in=wanted).exclude(power_group=group).update(power_group=group)


def daily(vms=None):
    """The daily schedules of single VMs that start them or shut them down: from before there were groups for it. They still run."""
    from instances.models import PowerSchedule

    rows = PowerSchedule.objects.filter(daily=True, action__in=("start", "shutdown"))
    return rows if vms is None else rows.filter(instance__in=vms)


def join(vm, key):
    """Puts a new VM in the power saving group with that key, when it is one of its cluster."""
    if group := next((row for row in by_hand(Cluster.of(vm.compute)) if str(row.pk) == str(key)), None):
        type(vm).objects.filter(pk=vm.pk).update(power_group=group)


@superuser_only
@require_GET
def page(request):
    from instances.models import Instance

    from . import inventory as fleet_tree

    navigation = fleet_tree.tree(request, list(Compute.objects.all()))
    if not navigation.get("active_cluster"):
        raise Http404
    cluster, now = Cluster.objects.get(pk=navigation["active_cluster"]), timezone.localtime()
    guests = list(Instance.objects.filter(compute__in=_members(cluster), is_template=False).select_related("compute").order_by("name"))
    vms, names = [vm for vm in guests if vm.power_group_id], {vm.uuid: vm for vm in guests}
    off, groups = closing(vms), [_dressed(group) for group in groups_of(cluster)]
    for group in groups:
        group.quiet_until = until(group, now) if group.enabled else None
        group.for_whom = chosen.told(group) if chosen.scope_of(group) != "instances" else ""
        group.story = story(group, names)
        group.inside = [vm for vm in vms if vm.power_group_id == group.pk]
        for vm in group.inside:
            vm.shut = vm.pk in off
    own = {}
    for row in daily(guests).select_related("instance").order_by("instance__name", "due"):
        own.setdefault(row.instance, []).append(row)
    return render(request, "computes/power_groups.html", {**navigation, "cluster": cluster, "own": own.items(), "own_vms": "&".join(f"vm={vm.pk}" for vm in own), "groups": groups, "now_at": round(100 * (now.hour * 60 + now.minute) / DAY, 2)})


def _asked(request, cluster, group, form):
    """Fills the group with what the form has; raises ValueError with what is wrong. The VMs chosen for it."""
    from instances.models import Instance

    group.name = " ".join(request.POST.get("name", "").split())[:40]
    group.enabled = request.POST.get("enabled") == "on"
    group.weekdays = "".join(sorted(day for day in set(request.POST.getlist("day")) if day in tuple("0123456")))
    single = form.is_valid() and form.cleaned_data["scope"] == "instances"
    vms = list(Instance.objects.filter(pk__in=[pk for pk in request.POST.getlist("vm") if single and pk.isdecimal() and len(pk) <= 18], compute__in=_members(cluster), is_template=False))
    group.chosen = {vm.pk for vm in vms}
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
    if not form.is_valid():
        raise ValueError(_("Choose the VMs."))
    group.tag, group.compute, group.vm_groups = form.cleaned_data["tag"], form.cleaned_data["compute"], form.cleaned_data["vm_groups"]
    return vms


@superuser_only
@require_http_methods(["GET", "POST"])
def edit(request, pk):
    """A power saving group, made or changed at the side of the page."""
    from instances.models import Instance

    cluster, key = get_object_or_404(Cluster, pk=pk), request.GET.get("group", "")
    group = get_object_or_404(PowerGroup, pk=key if key.isdecimal() and len(key) <= 18 else 0, cluster=cluster, removed=False) if key else PowerGroup(cluster=cluster)
    wrong, was, group.chosen = "", group.name, set(Instance.objects.filter(power_group=group).values_list("pk", flat=True)) if group.pk else set()
    if not group.pk and request.method == "GET":  # from the daily schedules of single VMs
        group.chosen = {int(pk) for pk in request.GET.getlist("vm") if pk.isdecimal() and len(pk) <= 18}
        times = {row.action: f"{timezone.localtime(row.due):%H:%M}" for row in daily(group.chosen)}
        group.starts, group.ends = times.get("shutdown", group.starts), times.get("start", group.ends)
    form = chosen.ScopeForm(request.POST if request.method == "POST" and "delete" not in request.POST else None, group, cluster, _members(cluster))
    if request.method == "POST" and "delete" in request.POST and group.pk:
        with audit(request, None, f"Cluster {cluster}", f"delete power saving group {group.name}"), transaction.atomic():
            Instance.objects.filter(power_group=group).update(power_group=None)
            PowerGroup.objects.filter(pk=group.pk).update(removed=True, enabled=False)  # the worker starts what it has shut down, and deletes it
        messages.success(request, _("The power saving group is removed. What it has shut down is started again."))
        return redirect(address(cluster))
    if request.method == "POST":
        try:
            vms = _asked(request, cluster, group, form)
            single = chosen.scope_of(group) == "instances"
            said_ = f"{group.starts} to {group.ends}, days {group.weekdays}, {(', '.join(sorted(vm.name for vm in vms)) or 'no VM') if single else chosen.told(group)}"
            with audit(request, None, f"Cluster {cluster}", f"power saving group {group.name}{'' if group.enabled else ' (off)'}: {said_}"), transaction.atomic():
                group.owner = request.user
                if group.pk:
                    group.save(update_fields=["name", "enabled", "owner", "starts", "ends", "weekdays", "tag", "compute", "vm_groups"])
                else:
                    group.save()
                if single:
                    Instance.objects.filter(power_group=group).exclude(pk__in=[vm.pk for vm in vms]).update(power_group=None)
                    Instance.objects.filter(pk__in=[vm.pk for vm in vms]).update(power_group=group)
                sync()
                replaced = daily(Instance.objects.filter(power_group=group)).delete()[0] if group.enabled else 0
        except ValueError as error:
            wrong = str(error)
        else:
            messages.success(request, _("Power saving group saved. It replaces the daily schedules its VMs had.") if replaced else _("Power saving group saved."))
            return redirect(address(cluster))
    hosts = _members(cluster)
    for host in hosts:
        host.guests = list(Instance.objects.filter(compute=host, is_template=False).select_related("power_group").order_by("name"))
        for vm in host.guests:
            vm.chosen, vm.elsewhere_in = vm.pk in group.chosen, vm.power_group if vm.power_group_id not in (None, group.pk) and not vm.power_group.removed else None
    return render(request, "computes/power_group.html", {"cluster": cluster, "group": _dressed(group), "form": form, "was": was, "hosts": hosts, "wrong": wrong})
