"""Lists to take along as CSV: the VMs, and what each cluster's VMs used."""
import csv

from django.db.models import Avg, Count
from django.http import HttpResponse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from datetime import timedelta

from accounts.models import UserInstance
from admin.decorators import superuser_only
from computes.models import Compute
from vmbackups.models import last_backups

from .forecast import DAYS, RANGES, sizes
from .levels import scope, within
from .models import Instance, VMSample

GIB = 2**30


def safe(value):
    """A text a spreadsheet does not take for a formula."""
    return "'" + value if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def answer(name, header, rows):
    response = HttpResponse(content_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{name}-{timezone.localdate():%Y%m%d}.csv"'})
    response.write("\ufeff")  # Excel reads it as UTF-8 then
    sheet = csv.writer(response)
    sheet.writerow(header)
    sheet.writerows([safe("" if value is None else value) for value in row] for row in rows)
    return response


def _time(value):
    return f"{timezone.localtime(value):%Y-%m-%d %H:%M}" if value else ""


def used(vms, days):
    """{VM's id: its means of the last days}"""
    return {row["instance"]: row for row in VMSample.objects.filter(instance__in=vms, at__gte=timezone.now() - timedelta(days=days)).order_by().values("instance").annotate(
        cpu=Avg("cpu"), memory=Avg("memory"), held=Avg("held"), network=Avg("network"), disk_io=Avg("disk_io"), readings=Count("pk"))}


def space(vms):
    """{VM's id: the bytes its disks took when last read}"""
    found = {}
    for pk, size in VMSample.objects.filter(instance__in=vms, disk_bytes__isnull=False).order_by("at").values_list("instance", "disk_bytes").iterator():
        found[pk] = size
    return found


def _hosts(request):
    return within(list(Compute.objects.all()), scope(request))


@never_cache
@superuser_only
@require_GET
def vms(request):
    rows = list(Instance.objects.filter(is_template=False, compute__in=_hosts(request)).select_related("compute").prefetch_related("tags").order_by("name"))
    known, means, disks, backups = sizes([vm.compute_id for vm in rows]), used(rows, 7), space(rows), last_backups([vm.uuid for vm in rows])
    owners = {}
    for owner in UserInstance.objects.filter(instance__in=rows):
        owners.setdefault(owner.instance_id, []).append(owner.user.username)
    return answer("vms", [_("VM"), _("State"), _("Host"), _("Organization"), _("Site"), _("Cluster"), _("VM group"), _("vCPUs"), _("Memory (MiB)"), _("Disk space (GiB)"),
                          _("CPU, mean of 7 days (%)"), _("Memory, mean of 7 days (%)"), _("Network, mean of 7 days (Mbit/s)"), _("Last backup"), _("Running since"), _("Needed until"),
                          _("Owners"), _("Tags"), "UUID"], [
        [vm.name, _("Running") if vm.running_id not in ("", "?") else _("Shut off") if vm.running_id == "" else "", vm.compute.name, vm.compute.customer, vm.compute.site_name, vm.compute.cluster,
         vm.vm_group, *((known[vm.pk][0], known[vm.pk][1] // 1024) if vm.pk in known else ("", "")), round(disks[vm.pk] / GIB, 1) if vm.pk in disks else "",
         *(_mean(means.get(vm.pk), key) for key in ("cpu", "memory", "network")), _time(backups.get(vm.uuid)), _time(vm.running_since), vm.expires.isoformat() if vm.expires else "",
         ", ".join(sorted(owners.get(vm.pk, []))), ", ".join(tag.name for tag in vm.tags.all()), vm.uuid] for vm in rows])


def _mean(row, key):
    value = None if row is None else row["held"] if key == "memory" and row["memory"] is None else row[key]
    return "" if value is None else round(value, 2)


@never_cache
@superuser_only
@require_GET
def usage(request):
    """What the VMs of each cluster were given, and used on the mean of the days."""
    days = int(text) if (text := request.GET.get("days", "")) in map(str, RANGES) else DAYS
    rows = list(Instance.objects.filter(is_template=False, compute__in=_hosts(request)).select_related("compute"))
    known, means, disks, groups = sizes([vm.compute_id for vm in rows]), used(rows, days), space(rows), {}
    for vm in rows:
        host = vm.compute
        group = groups.setdefault((host.customer, host.site_name, host.cluster), dict.fromkeys(("vms", "ran", "vcpus", "memory", "disk", "cores", "ram", "network", "disk_io"), 0))
        cores, memory = known.get(vm.pk, (0, 0))
        group["vms"] += 1
        group["vcpus"] += cores
        group["memory"] += memory / 2**20
        group["disk"] += disks.get(vm.pk, 0) / GIB
        if mean := means.get(vm.pk):
            held = mean["held"] if mean["memory"] is None else mean["memory"]
            group["ran"] += 1
            group["cores"] += cores * (mean["cpu"] or 0) / 100
            group["ram"] += memory / 2**20 * (held or 0) / 100
            group["network"] += mean["network"] or 0
            group["disk_io"] += mean["disk_io"] or 0
    return answer("usage", [_("Organization"), _("Site"), _("Cluster"), _("Days"), _("VMs"), _("VMs that ran"), _("vCPUs given"), _("Memory given (GiB)"), _("Disk space (GiB)"),
                            _("Cores used, mean"), _("Memory used, mean (GiB)"), _("Network, mean (Mbit/s)"), _("Disk I/O, mean (MB/s)")],
                  [[*place, days, row["vms"], row["ran"], row["vcpus"], *(round(row[key], 2) for key in ("memory", "disk", "cores", "ram", "network", "disk_io"))] for place, row in sorted(groups.items())])
