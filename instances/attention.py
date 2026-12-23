"""What needs a look in the whole panel, with what to do about it: the Needs attention page and the dashboard's count."""
from django.db.models import Q
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from admin.decorators import superuser_only
from operations.jobs import action_of
from operations.models import Operation
from operations.utils import shown_label

from .models import HostAlarm, Instance, PowerSchedule

SHOWN = 100


def _vms(**found):
    return Instance.objects.filter(is_template=False, **found).order_by("name")


def _unprotected():
    """The VMs without a usable backup; none is missed where nothing is backed up."""
    from vmbackups.models import BackupTarget
    from vmbackups.views import protection

    if not BackupTarget.objects.exists():
        return []
    return [row for row in protection()["coverage"] if not row.point]


def found():
    """The findings: of the VMs as the monitor last read them, a few minutes ago at most."""
    return {
        "differs": _vms(config_differs=True),
        "disks": _vms().exclude(disk_warning=""),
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
    totals = {name: len(part) if isinstance(part, list) else part.count() for name, part in rows.items()}
    rows = {name: list(part[:SHOWN]) for name, part in rows.items()}
    due = dict(PowerSchedule.objects.filter(action="restart", daily=False, instance__in=rows["differs"]).values_list("instance", "due"))
    for vm in rows["differs"]:
        vm.restart_due = due.get(vm.pk)
    for op in rows["jobs"]:
        op.action, op.display = action_of(op), shown_label(op, request.user)
    return render(request, "attention.html", {**rows, "totals": totals, "total": sum(totals.values()), "shown": SHOWN})
