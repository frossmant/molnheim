"""The dashboard's heatmap: a cell for each VM, coloured by its CPU, memory or disks of the last hour. With no level chosen
it has the busiest VMs of all; an organization, site or cluster has all of its own, by what is below it."""
from datetime import timedelta

from accounts.rights import visible_vms, vm_rights
from django.db.models import Avg
from django.utils import timezone
from django.utils.translation import gettext as _

from .levels import KEYS
from .models import Instance, VMSample

STEPS = (5, 10, 25, 50, 75, 90)  # where a cell's colour changes, %
COUNTS = (25, 50, 100)  # how many of the busiest are shown
MOST = 2000  # cells of a level


def step(value):
    """The colour of the use: 0 to len(STEPS), or "" where there is no reading."""
    return "" if value is None else sum(value >= limit for limit in STEPS)


def build(user, names, hosts):
    """hosts: those of the level, or None for a user who sees none and gets their own VMs alone."""
    vms = visible_vms(user, Instance.objects.filter(is_template=False)).select_related("compute").order_by("name")
    if hosts is not None and names:
        vms = vms.filter(compute__in=[host.pk for host in hosts])
    if not user.is_superuser:
        vms = [vm for vm in vms.prefetch_related("userinstance_set") if "details" in (vm_rights(user, vm) or ())]
    vms = list(vms)
    use = {row["instance"]: row for row in VMSample.objects.filter(
        level=VMSample.RAW, at__gte=timezone.now() - timedelta(hours=1), instance__in=[vm.pk for vm in vms]).order_by()
        .values("instance").annotate(cpu=Avg("cpu"), memory=Avg("memory"), held=Avg("held"), disk=Avg("disk_io"), wait=Avg("disk_ms"))}
    cells = []
    for vm in vms:
        now = use.get(vm.pk, {})
        cpu = now.get("cpu")
        memory = now.get("memory") if now.get("memory") is not None else now.get("held")
        cells.append({"pk": vm.pk, "name": vm.name, "host": vm.compute, "group": vm.vm_group, "cpu": cpu, "memory": memory, "disk": now.get("disk"), "wait": now.get("wait"),
                      "step": step(cpu), "held": now.get("memory") is None and memory is not None})
    read = [cell for cell in cells if cell["cpu"] is not None or cell["memory"] is not None]
    result = {"total": len(cells), "read": len(read), "counts": COUNTS, "steps": STEPS, "busiest": not names}
    if not names:
        chosen = {cell["pk"]: cell for key in ("cpu", "memory", "disk", "wait") for cell in sorted(read, key=lambda one: -(one[key] or 0))[:COUNTS[-1]]}
        groups = {"": list(chosen.values())}
    else:
        of = KEYS[len(names)][1] if len(names) < len(KEYS) else lambda host: host.name
        groups = {}
        for cell in cells[:MOST]:
            groups.setdefault(of(cell["host"]) or _("Default"), []).append(cell)
    result["groups"] = [(name, sorted(groups[name], key=lambda one: (-(one["cpu"] if one["cpu"] is not None else -1), one["name"])))
                        for name in sorted(groups, key=str.casefold)]
    return result
