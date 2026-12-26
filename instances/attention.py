"""What needs a look in the whole panel, with what to do about it: the Needs attention page and the dashboard's count."""
import hashlib
from datetime import timedelta
from uuid import UUID

from django.db.models import F, Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from admin.decorators import superuser_only
from appsettings.panel_backup import trouble as panel_trouble
from computes import bmc, elsewhere, focus, hardware, lost, pool, tools, writeback
from computes.apart import broken
from computes.models import Compute
from logs.audit import audit, audit_vm
from molnheim import sealed
from operations.claims import instance_key
from operations.jobs import action_of
from operations.models import Operation, last_seen, worker_gone
from operations.utils import shown_label

from . import services, snooze
from .activity import percent_done
from .expiry import expired
from .forecast import filling
from .models import HostAlarm, Instance, PowerSchedule


SNAPSHOT_OLD = timedelta(days=30)
JOBS = 100  # the newest failed ones the page lists
LEVELS = ("emergency", "critical", "warning", "notice", "information")  # the list's order
# the kinds of finding, in the order of the list within a level: its name, and its level where that is the same for all
KINDS = {
    "alarms": (_("Host alarm"), None),
    "services": (_("Service check"), None),
    "jobs": (_("Failed job"), None),
    "filling": (_("Storage pool soon full"), None),
    "unwritten": (_("No limit for unwritten data"), None),
    "tools": (_("No tool to read the BMC"), "notice"),
    "loss": (_("VMs that fit on no other host"), "warning"),
    "pool": (_("More given to VMs than there is"), "warning"),
    "share": (_("VM group that has nearly all of its share"), "notice"),
    "panel": (_("Backup of the panel"), "warning"),
    "norestart": (_("VMs that could not start on another host"), "warning"),
    "outside": (_("VM outside its redundancy group"), "warning"),
    "bmc": (_("BMC that does not answer"), "warning"),
    "unequal": (_("Host without an equal"), "warning"),
    "together": (_("Placement rule not kept"), "warning"),
    "unprotected": (_("Missing or overdue backup"), None),
    "expired": (_("End day reached"), "notice"),
    "agents": (_("Guest agent"), "warning"),
    "disks": (_("Disk to fix"), "warning"),
    "patches": (_("Missing patches"), None),
    "snapshots": (_("Old snapshots"), "notice"),
    "differs": (_("Running with other settings than saved"), "information"),
}


def _level(kind, row, outage):
    if kind == "alarms":
        return ("emergency" if outage else "critical") if row.category == "offline" else "warning"
    if kind == "services":
        return "critical" if row.state == services.DOWN else "warning"
    if kind == "jobs":
        return "critical" if row.critical else "warning"
    if kind == "filling":
        return "critical" if row["left"] <= 7 else "warning"
    if kind == "patches":
        return "warning" if row.security else "notice"
    if kind == "unwritten":
        return "warning" if row["backs_up"] else "notice"
    return "warning" if row.overdue else "notice"  # unprotected


def _host(kind, row):
    if kind in ("pool", "share", "panel"):
        return None
    if kind == "jobs":
        return row.host
    if kind in ("filling", "together", "unwritten", "loss", "tools", "unequal"):
        return row["host"]
    if kind == "patches":
        return row.host
    if kind == "bmc":
        return row
    if kind == "services":
        return row.instance.compute
    return row.vm.compute if kind == "unprotected" else row.compute


def _vm(item):
    """The VM the finding is of, if it is of one."""
    kind, row = item["kind"], item["row"]
    if kind == "jobs":
        return getattr(row, "vm", None)
    return row.vm if kind == "unprotected" else row.instance if kind in ("patches", "services") else row if isinstance(row, Instance) else None


def _working(items):
    """Gives each item of a VM the job that works on it now: what the finding asks for may be on its way."""
    active = {op.resource: op for op in Operation.objects.filter(state__in=Operation.ACTIVE, resource__startswith=instance_key(""))
              .only("resource", "kind", "result", "phase", "state", "progress_done", "progress_total", "progress_at", "progress_speed", "started_at", "heartbeat_at").order_by("created_at")}
    for item in items:
        vm = _vm(item) if item["kind"] != "jobs" else None  # a failed one is told of, whatever works on its VM now
        item["job"] = job = active.get(instance_key(vm.uuid)) if vm else None
        if job:
            job.action, job.percent = gettext(action_of(job)), percent_done(job.progress_done, job.progress_total)
    return items


def listed(rows, outage):
    """Every finding as an item of one list, the gravest first."""
    items = [{"kind": kind, "name": name, "row": row, "host": _host(kind, row), "level": level or _level(kind, row, outage)}
             for kind, (name, level) in KINDS.items() for row in rows[kind]]
    return sorted(items, key=lambda item: LEVELS.index(item["level"]))


GROUPED = 3  # findings of one cause that make a group


def _cause(item):
    """(what tells it from others of its kind and level, how a group of it is called)"""
    kind, row = item["kind"], item["row"]
    if kind == "jobs":
        return f"{row.kind}:{row.state}", gettext(row.action)
    if kind == "alarms":
        return row.category, item["name"]
    if kind == "agents":
        return row.agent_issue, gettext("Guest agent channel missing") if row.agent_issue == "missing" else gettext("Guest agent not connected")
    if kind == "disks":
        return row.disk_warning, row.disk_warning
    if kind == "patches":
        return str(bool(row.security)), gettext("Security patches missing") if row.security else gettext("Waits for a restart to use installed patches")
    if kind == "services":
        return row.state, gettext("Does not answer") if row.state == services.DOWN else gettext("Certificate ends soon")
    if kind == "unprotected":
        return f"{bool(row.point)}", gettext("Backup overdue") if row.point else gettext("No usable backup")
    return "", item["name"]


def _about(item):
    """What the finding is of, for a group's line."""
    kind, row = item["kind"], item["row"]
    if kind == "jobs":
        return row.display
    if kind == "filling":
        return row["name"]
    if kind == "together":
        return row["rule"].name
    if kind == "panel":
        return "Molnheim"
    if kind == "share":
        return row["group"]
    if kind == "pool":
        return row["cluster"].name
    if kind in ("unwritten", "loss", "tools", "unequal"):
        return row["host"].name
    if kind == "alarms":
        return row.compute.name
    if kind == "services":
        return f"{row.instance.name}: {row.name}"
    if kind == "patches":
        return (row.instance or row.compute).name
    return row.vm.name if kind == "unprotected" else row.name


def _acknowledgeable(item):
    kind, row = item["kind"], item["row"]
    return row.state == Operation.FAILED if kind == "jobs" else kind in ("alarms", "patches", "snapshots", "unwritten", "loss")


def key_of(kind, row):
    """What a finding is known by while it is hidden (snooze)."""
    if kind == "filling":
        return f"{row['host'].pk}:{row['name']}"[:255]
    if kind == "together":
        return f"{row['rule'].pk}:{row['host'].pk}"
    if kind == "panel":
        return "panel"
    if kind == "share":
        return f"{row['cluster'].pk}:{row['group']}"
    if kind == "pool":
        return str(row["cluster"].pk)
    if kind in ("unwritten", "loss", "tools", "unequal"):
        return str(row["host"].pk)
    return str(row.vm.pk if kind == "unprotected" else row.pk)


def grouped(items):
    """The list's entries: {"item"}; a group, {"found", ...}, where the first of three or more with one cause would be; or
    {"vm", "items", "job"}, where the first of several left of one VM would be."""
    causes = {}
    for item in items:
        cause, title = _cause(item)
        item["about"], item["key"] = _about(item), key_of(item["kind"], item["row"])
        item["id"] = "" if item["kind"] == "panel" else item["row"]["cluster"].pk if item["kind"] in ("pool", "share") else item["row"]["host"].pk if item["kind"] in ("unwritten", "loss", "tools", "unequal") else getattr(item["row"], "pk", "")
        causes.setdefault((item["level"], item["kind"], cause), (title, []))[1].append(item)
    entries = []
    for (level, kind, cause), (title, same) in causes.items():  # in the order of each one's first
        if len(same) < GROUPED:
            entries += [{"item": item, "level": level} for item in same]
        else:
            entries.append({"found": same, "level": level, "kind": kind, "title": title, "names": ", ".join(item["about"] for item in same),
                            "key": hashlib.sha256(f"{level}:{kind}:{cause}".encode()).hexdigest()[:12], "acknowledge": all(map(_acknowledgeable, same))})
    of_vm = {}
    for entry in entries:
        if "item" in entry and (vm := _vm(entry["item"])):
            of_vm.setdefault(vm.pk, []).append(entry["item"])
    told, result = set(), []
    for entry in entries:
        vm = _vm(entry["item"]) if "item" in entry else None
        if not vm or len(of_vm[vm.pk]) == 1:
            result.append(entry)
        elif vm.pk not in told:
            told.add(vm.pk)
            items = of_vm[vm.pk]
            result.append({"vm": vm, "items": items, "level": entry["level"], "job": next((item["job"] for item in items if item.get("job")), None)})
    return result


def _vms(**found):
    return Instance.objects.filter(is_template=False, **found).order_by("name")


def _unprotected():
    """The VMs without a usable backup; none is missed where nothing is backed up."""
    from vmbackups.models import BackupPolicy, BackupTarget
    from vmbackups.utils import pending_deletes
    from vmbackups.views import protection

    if not BackupTarget.objects.exists():
        return []
    schedules = ((policy, vm) for policy in BackupPolicy.objects.filter(enabled=True)
                 for vm in policy.vms().only("pk", "compute"))
    coverage = protection(schedules=schedules, deleting=pending_deletes())["coverage"]
    return [row for row in coverage if not row.point or row.overdue]


def _unpatched():
    """The VMs and hosts that miss security patches or wait for a restart, as the patch management tells."""
    from patches.models import PatchServer, PatchState

    if not PatchServer.objects.filter(enabled=True).exists():
        return []
    rows = PatchState.objects.filter(Q(security__gt=0) | Q(reboot=True)).exclude(instance=None, compute=None)
    return [row for row in rows.select_related("instance__compute", "compute").order_by("-security", "name") if row.accepted != row.sign]


def found():
    """The findings: of the VMs as the monitor last read them, a few minutes ago at most."""
    rows = {
        "expired": expired().select_related("compute"),
        "agents": _vms(agent_acknowledged=False).exclude(agent_issue="").select_related("compute"),
        "differs": _vms(config_differs=True),
        "disks": _vms(disk_acknowledged=False).exclude(disk_warning=""),
        "filling": filling(),
        "together": broken(),
        "patches": _unpatched(),
        "unwritten": writeback.unlimited(),
        "tools": tools.unread(),
        "services": services.failing(),
        "loss": lost.unsafe(),
        "pool": pool.failing(),
        "share": pool.nearly(),
        "panel": [{"why": why}] if (why := panel_trouble()) else [],
        "norestart": elsewhere.failing(),
        "outside": focus.outside(),
        "bmc": bmc.failing(),
        "unequal": focus.unequal(),
        "snapshots": _vms(oldest_snapshot__lt=timezone.now() - SNAPSHOT_OLD).filter(
            Q(snapshots_acknowledged=None) | ~Q(snapshots_acknowledged=F("oldest_snapshot"))).select_related("compute"),
        "unprotected": _unprotected(),
        "jobs": Operation.objects.filter(Q(state=Operation.FAILED) | Q(state=Operation.UNCERTAIN), resolution="").order_by("-created_at"),
        "alarms": HostAlarm.objects.filter(resolved_at=None, acknowledged_at=None).select_related("compute").order_by("-opened_at"),
    }
    for kind, keys in snooze.hidden().items():
        if isinstance(rows.get(kind), list):
            rows[kind] = [row for row in rows[kind] if key_of(kind, row) not in keys]
        elif kind in rows:
            rows[kind] = rows[kind].exclude(pk__in=keys)
    return rows


def count():
    return sum(len(rows) if isinstance(rows, list) else rows.count() for rows in found().values())


@never_cache
@superuser_only
@require_GET
def attention(request):
    from .dashboard import latest
    from .monitoring import thresholds

    rows = found()
    rows["disks"] = rows["disks"].select_related("compute").order_by("disk_warning", "name")
    rows["differs"] = rows["differs"].select_related("compute")
    failed = rows["jobs"].count()
    rows["jobs"] = rows["jobs"][:JOBS]
    totals = {**{name: len(part) for name, part in rows.items()}, "jobs": failed}
    hosts = {host.name: host for host in Compute.objects.all()}
    offline = {a.compute_id for a in rows["alarms"] if a.category == "offline"}
    outage = len(hosts) > 1 and all(host.pk in offline for host in hosts.values())
    uuids = [op.resource.partition(":")[2] for op in rows["jobs"] if op.resource.startswith("instance:")]
    owners = {vm.uuid: vm for vm in Instance.objects.filter(uuid__in=uuids).select_related("compute")}
    due = dict(PowerSchedule.objects.filter(action="restart", daily=False, instance__in=rows["differs"]).values_list("instance", "due"))
    for vm in rows["differs"]:
        vm.restart_due = due.get(vm.pk)
    for op in rows["jobs"]:
        kind, _, key = op.resource.partition(":")
        op.vm = owners.get(key) if kind == "instance" else None
        op.host = hosts.get(op.resource_label.rpartition("/")[0] or op.resource_label)
        if not op.host:
            if op.vm:
                op.host = op.vm.compute
            elif kind == "compute":
                op.host = next((h for h in hosts.values() if str(h.pk) == key), None)
        op.critical = op.state == Operation.UNCERTAIN or op.kind == "backup.create"
        op.action, op.display = gettext(action_of(op)), shown_label(op, request.user)
    items = _working(listed(rows, outage))
    known = HostAlarm.objects.select_related("compute", "acknowledged_by")
    return render(request, "attention.html", {
        "items": items, "entries": grouped(items), "totals": totals, "total": sum(totals.values()), "jobs": len(rows["jobs"]),
        "writeback_commands": writeback.commands(), "hosts_read": sum(map(hardware.enabled, hosts.values())), "hosts_all": len(hosts),
        "worker_offline": worker_gone(last_seen()), "unreadable": sealed.unreadable(), "stale": [host for host in latest() if not host.fresh], "limits": thresholds(),
        "asleep": snooze.Snooze.objects.filter(until__gt=timezone.now()).select_related("user").order_by("until"), "kinds": {kind: name for kind, (name, _level) in KINDS.items()},
        "acknowledged": known.filter(resolved_at=None).exclude(acknowledged_at=None).order_by("-opened_at"),
        "recovered": known.exclude(resolved_at=None).order_by("-resolved_at")[:20]})


@superuser_only
@require_POST
def acknowledge_snapshots(request, pk):
    """Until its oldest snapshot is another one."""
    vm = get_object_or_404(Instance, pk=pk, is_template=False)
    with audit_vm(request, vm, "acknowledge old snapshots"):
        Instance.objects.filter(pk=pk).update(snapshots_acknowledged=vm.oldest_snapshot)
    return redirect("attention")


@superuser_only
@require_POST
def acknowledge_unwritten(request, pk):
    """Until the host has another setting."""
    host = get_object_or_404(Compute, pk=pk, writeback__isnull=False)
    with audit(request, host, f"Compute {host.name}", "acknowledge unwritten data limit"):
        Compute.objects.filter(pk=pk).update(writeback_accepted=writeback.sign(host.writeback))
    return redirect("attention")


@superuser_only
@require_POST
def acknowledge_many(request, kind):
    """The findings of a group, each as its own button would."""
    from operations.jobs import acknowledge
    from patches.models import PatchState

    numbers = [int(pk) for pk in request.POST.getlist("id") if pk.isdecimal() and len(pk) <= 18]
    if kind == "jobs":
        try:
            uuids = [UUID(pk) for pk in request.POST.getlist("id")]
        except ValueError:
            return HttpResponse(status=400)
        for op in Operation.visible_to(request.user).filter(state=Operation.FAILED, resolution="", pk__in=uuids):
            with audit(request, None, f"Job {op.pk}", "acknowledge"):
                acknowledge(request.user, op)
    elif kind == "alarms":
        HostAlarm.objects.filter(pk__in=numbers, resolved_at=None, acknowledged_at=None).update(acknowledged_at=timezone.now(), acknowledged_by=request.user)
    elif kind == "patches":
        for state in PatchState.objects.filter(pk__in=numbers).select_related("instance", "compute"):
            with audit(request, state.host, f"Patches of {state.name}", "acknowledge missing patches"):
                PatchState.objects.filter(pk=state.pk).update(accepted=state.sign)
    elif kind == "snapshots":
        for vm in _vms(pk__in=numbers):
            with audit_vm(request, vm, "acknowledge old snapshots"):
                Instance.objects.filter(pk=vm.pk).update(snapshots_acknowledged=vm.oldest_snapshot)
    elif kind == "unwritten":
        for host in Compute.objects.filter(pk__in=numbers, writeback__isnull=False):
            with audit(request, host, f"Compute {host.name}", "acknowledge unwritten data limit"):
                Compute.objects.filter(pk=host.pk).update(writeback_accepted=writeback.sign(host.writeback))
    elif kind == "loss":
        for host in Compute.objects.filter(pk__in=numbers).exclude(loss={}):
            with audit(request, host, f"Compute {host.name}", "acknowledge VMs that fit on no other host"):
                Compute.objects.filter(pk=host.pk).update(loss_accepted=lost.sign(host))
    else:
        raise Http404
    return redirect("attention")
