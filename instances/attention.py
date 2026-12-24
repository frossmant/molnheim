"""What needs a look in the whole panel, with what to do about it: the Needs attention page and the dashboard's count."""
from datetime import timedelta

from django.db.models import F, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from admin.decorators import superuser_only
from computes import hardware, writeback
from computes.apart import broken
from computes.models import Compute
from logs.audit import audit, audit_vm
from operations.claims import instance_key
from operations.jobs import action_of
from operations.models import Operation
from operations.utils import shown_label

from .activity import percent_done
from .forecast import filling
from .models import HostAlarm, Instance, PowerSchedule


SNAPSHOT_OLD = timedelta(days=30)
JOBS = 100  # the newest failed ones the page lists
LEVELS = ("emergency", "critical", "warning", "notice", "information")  # the list's order
# the kinds of finding, in the order of the list within a level: its name, and its level where that is the same for all
KINDS = {
    "alarms": (_("Host alarm"), None),
    "jobs": (_("Failed job"), None),
    "filling": (_("Storage pool soon full"), None),
    "unwritten": (_("No limit for unwritten data"), None),
    "together": (_("To be kept on different hosts"), "warning"),
    "unprotected": (_("Missing or overdue backup"), None),
    "agents": (_("Guest agent"), "warning"),
    "disks": (_("Disk to fix"), "warning"),
    "patches": (_("Missing patches"), None),
    "snapshots": (_("Old snapshots"), "notice"),
    "differs": (_("Running with other settings than saved"), "information"),
}


def _level(kind, row, outage):
    if kind == "alarms":
        return ("emergency" if outage else "critical") if row.category == "offline" else "warning"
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
    if kind == "jobs":
        return row.host
    if kind in ("filling", "together", "unwritten"):
        return row["host"]
    if kind == "patches":
        return row.host
    return row.vm.compute if kind == "unprotected" else row.compute


def _working(items):
    """Gives each item of a VM the job that works on it now: what the finding asks for may be on its way."""
    active = {op.resource: op for op in Operation.objects.filter(state__in=Operation.ACTIVE, resource__startswith=instance_key(""))
              .only("resource", "kind", "result", "phase", "state", "progress_done", "progress_total", "progress_at", "progress_speed", "started_at", "heartbeat_at").order_by("created_at")}
    for item in items:
        row = item["row"]
        vm = row.vm if item["kind"] == "unprotected" else row if isinstance(row, Instance) else None
        item["job"] = job = active.get(instance_key(vm.uuid)) if vm else None
        if job:
            job.action, job.percent = action_of(job), percent_done(job.progress_done, job.progress_total)
    return items


def listed(rows, outage):
    """Every finding as an item of one list, the gravest first."""
    items = [{"kind": kind, "name": name, "row": row, "host": _host(kind, row), "level": level or _level(kind, row, outage)}
             for kind, (name, level) in KINDS.items() for row in rows[kind]]
    return sorted(items, key=lambda item: LEVELS.index(item["level"]))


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
    return {
        "agents": _vms(agent_acknowledged=False).exclude(agent_issue="").select_related("compute"),
        "differs": _vms(config_differs=True),
        "disks": _vms(disk_acknowledged=False).exclude(disk_warning=""),
        "filling": filling(),
        "together": broken(),
        "patches": _unpatched(),
        "unwritten": writeback.unlimited(),
        "snapshots": _vms(oldest_snapshot__lt=timezone.now() - SNAPSHOT_OLD).filter(
            Q(snapshots_acknowledged=None) | ~Q(snapshots_acknowledged=F("oldest_snapshot"))).select_related("compute"),
        "unprotected": _unprotected(),
        "jobs": Operation.objects.filter(Q(state=Operation.FAILED) | Q(state=Operation.UNCERTAIN), resolution="").order_by("-created_at"),
        "alarms": HostAlarm.objects.filter(resolved_at=None, acknowledged_at=None).select_related("compute").order_by("-opened_at"),
    }


def count():
    return sum(len(rows) if isinstance(rows, list) else rows.count() for rows in found().values())


@never_cache
@superuser_only
@require_GET
def attention(request):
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
    owners = {vm.uuid: vm.compute for vm in Instance.objects.filter(uuid__in=uuids).select_related("compute")}
    due = dict(PowerSchedule.objects.filter(action="restart", daily=False, instance__in=rows["differs"]).values_list("instance", "due"))
    for vm in rows["differs"]:
        vm.restart_due = due.get(vm.pk)
    for op in rows["jobs"]:
        kind, _, key = op.resource.partition(":")
        op.host = hosts.get(op.resource_label.rpartition("/")[0] or op.resource_label)
        if not op.host:
            if kind == "instance":
                op.host = owners.get(key)
            elif kind == "compute":
                op.host = next((h for h in hosts.values() if str(h.pk) == key), None)
        op.critical = op.state == Operation.UNCERTAIN or op.kind == "backup.create"
        op.action, op.display = action_of(op), shown_label(op, request.user)
    return render(request, "attention.html", {
        "items": _working(listed(rows, outage)), "totals": totals, "total": sum(totals.values()), "jobs": len(rows["jobs"]),
        "writeback_commands": writeback.commands(), "hosts_read": sum(map(hardware.enabled, hosts.values())), "hosts_all": len(hosts)})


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
