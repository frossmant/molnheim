"""When the hosts and their storage pools are full, from their use per day (monitoring, usage.note_pools)."""
from datetime import timedelta

from django.db.models import Avg, OuterRef, Subquery
from django.db.models.functions import TruncDay
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from admin.decorators import superuser_only
from .models import HostSample, Instance, PoolSample, VMSample

DAYS = 30  # the trend is of the last month
LEAST = 7  # days a pool is watched before it has one
SOON = 30  # days left that need attention


def trend(points):
    """Bytes a day, the slope of the least-squares line through [(day number, bytes)]; None while there are too few."""
    if len(points) < 5 or points[-1][0] - points[0][0] < LEAST:
        return None
    middle_x, middle_y = (sum(column) / len(points) for column in zip(*points))
    return sum((x - middle_x) * (y - middle_y) for x, y in points) / sum((x - middle_x) ** 2 for x, _y in points)


def pools():
    """The pools as last read this week, those full first; one that hosts of a cluster share is one row."""
    today = timezone.localdate()
    found = {}
    for row in PoolSample.objects.filter(day__gt=today - timedelta(days=DAYS)).select_related("compute").order_by("day"):
        found.setdefault((row.compute_id, row.name), []).append(row)
    rows = {}
    for (_compute, name), days in found.items():
        last, host = days[-1], days[-1].compute
        if last.day < today - timedelta(days=LEAST):
            continue  # stopped or deleted
        # a pool enlarged meanwhile has its trend from then on
        days = [day for day in days if day.capacity == last.capacity]
        slope = trend([(day.day.toordinal(), day.used) for day in days])
        left = None if slope is None or slope < last.capacity / 10**5 else max(0, int((last.capacity - last.used) / slope))
        shared = rows.get((host.customer, host.site_name, host.cluster, name, last.capacity)) if host.cluster else None
        if shared:
            shared["hosts"].append(host)
            continue
        key = (host.customer, host.site_name, host.cluster, name, last.capacity) if host.cluster else (host.pk, name)
        rows[key] = {"name": name, "hosts": [host], "host": host, "capacity": last.capacity, "used": last.used,
                     "percent": round(100 * last.used / last.capacity), "watched": len(days),
                     "growth": None if slope is None else round(slope * 7), "left": left if left is None or left <= 3650 else None,
                     "known": slope is not None, "full": today + timedelta(days=left) if left is not None and left <= 3650 else None}
    return sorted(rows.values(), key=lambda row: (row["left"] is None, row["left"] or 0, -row["percent"]))


def filling():
    return [row for row in pools() if row["left"] is not None and row["left"] <= SOON]


def growth(limit=15):
    """The VMs whose disks took the most more of their storage in the last month."""
    readings = VMSample.objects.filter(instance=OuterRef("pk"), at__gte=timezone.now() - timedelta(days=DAYS), disk_bytes__isnull=False)
    vms = Instance.objects.filter(is_template=False).select_related("compute").annotate(
        first=Subquery(readings.order_by("at").values("disk_bytes")[:1]),
        since=Subquery(readings.order_by("at").values("at")[:1]),
        now=Subquery(readings.order_by("-at").values("disk_bytes")[:1])).filter(now__gt=0)
    grown = [vm for vm in vms if vm.now > vm.first]
    for vm in grown:
        vm.more = vm.now - vm.first
    return sorted(grown, key=lambda vm: -vm.more)[:limit]


FULL = 90  # percent of its CPU or memory in use: a host is full, before its last tenth


def load_trends(hosts):
    """Gives each host growth, {cpu and memory: percent points a week, None while it is not known}, and full, the
    (days left, key) of the one that reaches FULL first, from each day's mean of the last DAYS days."""
    days = {}
    for row in (HostSample.objects.filter(online=True, at__gte=timezone.now() - timedelta(days=DAYS)).order_by()
                .annotate(day=TruncDay("at")).values("compute", "day").annotate(cpu_mean=Avg("cpu"), memory_mean=Avg("memory"))):
        days.setdefault(row["compute"], []).append(row)
    for host in hosts:
        rows = sorted(days.get(host.pk, ()), key=lambda row: row["day"])
        host.watched, host.growth, left = len(rows), {}, []
        for key in ("cpu", "memory"):
            points = [(row["day"].toordinal(), row[f"{key}_mean"]) for row in rows if row[f"{key}_mean"] is not None]
            slope = trend(points)
            host.growth[key] = None if slope is None else round(slope * 7, 1)
            if slope is not None and slope >= 0.03:  # less than a point a month is noise
                left.append((max(0, int((FULL - points[-1][1]) / slope)), key))
        host.full = min(left, default=None)
        if host.full and host.full[0] > 3650:
            host.full = None
        host.known = any(value is not None for value in host.growth.values())
        host.full_on = timezone.localdate() + timedelta(days=host.full[0]) if host.full else None
    return hosts


@never_cache
@superuser_only
@require_GET
def storage(request):
    return render(request, "storage_forecast.html", {"tab": "storage", "pools": pools(), "vms": growth(), "days": DAYS, "least": LEAST})
