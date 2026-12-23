"""What needs a look in the whole panel, with what to do about it: the Needs attention page and the dashboard's count."""
from django.db.models import Q
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from admin.decorators import superuser_only
from computes.models import Compute
from operations.jobs import action_of
from operations.models import Operation
from operations.utils import shown_label

from .models import HostAlarm, Instance, PowerSchedule


JOBS = 100  # the newest failed ones the page lists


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


def found():
    """The findings: of the VMs as the monitor last read them, a few minutes ago at most."""
    return {
        "agents": _vms(agent_acknowledged=False).exclude(agent_issue="").select_related("compute"),
        "differs": _vms(config_differs=True),
        "disks": _vms(disk_acknowledged=False).exclude(disk_warning=""),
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
    return render(request, "attention.html", {**rows, "outage": outage, "totals": totals, "total": sum(totals.values())})
