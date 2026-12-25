"""The resource forecast: what the hosts' processors, memory, storage and network were used for, day by day, and where that leads if it goes on.
Physical: the hosts, for everything, an organization, a site, a cluster, a host or a storage pool. Logical: the VMs, down to a VM group and a VM.
All of it is what the monitor kept (monitoring, usage, traffic); no host is asked."""
import re
from datetime import date, datetime, time, timedelta
from math import sqrt
from urllib.parse import urlencode

from django.db.models import Avg, Max, OuterRef, Subquery
from django.db.models.functions import TruncDay, TruncHour
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from admin.decorators import superuser_only
from computes.models import Cluster
from .levels import KEYS, scope, within
from .models import HostSample, HostTraffic, Instance, PoolSample, SavedConfig, VMSample

DAYS = 30  # the trend is of the last month, unless another range is chosen
RANGES = (30, 90, 365)
LEAST = 7  # days something is watched before it has one
SOON = 30  # days left that need attention
FULL = 90  # percent of its CPU or memory in use: a host is full, before its last tenth
FAR = 3 * 365  # days; a line of some weeks says nothing about later
TOP = 10
RESOURCES = {"processors": gettext_lazy("Processors"), "memory": gettext_lazy("Memory"), "storage": gettext_lazy("Storage"), "network": gettext_lazy("Network")}
LOGICAL = {"vms": gettext_lazy("Overview"), **{f"vm-{slug}": title for slug, title in RESOURCES.items()}}
VM_KEYS = {"vm-processors": "cpu", "vm-memory": "memory", "vm-storage": "disk", "vm-network": "network"}  # -> the figure of a VM (VM_LOOKS)
CHARTS = 8  # pools or fewer: each has its own graph on the page of the storage


class Line:
    """The least-squares line through [(day number, value)], and how far the days were from it."""

    def __init__(self, points):
        count = len(points)
        self.middle, mean = (sum(column) / count for column in zip(*points))
        self.spread = sum((x - self.middle) ** 2 for x, _y in points)
        self.slope = sum((x - self.middle) * (y - mean) for x, y in points) / self.spread
        self.mean, self.count = mean, count
        self.off = sqrt(sum((y - self.at(x)) ** 2 for x, y in points) / max(1, count - 2))

    def at(self, x):
        return self.mean + self.slope * (x - self.middle)

    def give(self, x):
        """How far a day may well be from the line: 19 of 20 days are nearer."""
        return 2 * self.off * sqrt(1 + 1 / self.count + (x - self.middle) ** 2 / self.spread)

    def reaches(self, limit, start, least):
        """Days from start until the line is at limit; None when it grows by less than least a day, or that is out of sight."""
        if self.slope < least:
            return None
        left = max(0, int(self.middle + (limit - self.mean) / self.slope - start))
        return left if left <= FAR else None


def line(points):
    """The Line of [(day number, value)], or None while there are too few."""
    if len(points) < 5 or points[-1][0] - points[0][0] < LEAST:
        return None
    return Line(points)


def trend(points):
    """The slope a day of the points' line; None while there are too few."""
    found = line(points)
    return found and found.slope


# -- storage -----------------------------------------------------------------

def _place(host):
    return (host.customer, host.site_name, host.cluster) if host.cluster else (host.pk,)


def pools(hosts=None, days=DAYS):
    """The pools as last read this week, those full first; one that hosts of a cluster share is one row. beside: the names of the pools whose files
    are on the same volume, as two folders of one NAS share are: its space counts once (volumes)."""
    today = timezone.localdate()
    own = None if hosts is None else {host.pk for host in hosts}
    found = {}
    for row in PoolSample.objects.filter(day__gt=today - timedelta(days=days)).select_related("compute").order_by("day"):
        if own is None or row.compute_id in own:
            found.setdefault((row.compute_id, row.name), []).append(row)
    rows = {}
    for (_compute, name), read in found.items():
        last, host = read[-1], read[-1].compute
        if last.day < today - timedelta(days=LEAST):
            continue  # stopped or deleted
        # a pool enlarged meanwhile has its trend from then on
        read = [day for day in read if day.capacity == last.capacity]
        way = line([(day.day.toordinal(), day.used) for day in read])
        left = way and way.reaches(last.capacity, last.day.toordinal(), last.capacity / 10**5)
        key = (*_place(host), name, last.capacity)
        if host.cluster and key in rows:
            rows[key]["hosts"].append(host)
            continue
        rows[key] = {"name": name, "hosts": [host], "host": host, "place": _place(host), "capacity": last.capacity, "used": last.used,
                     "percent": round(100 * last.used / last.capacity), "free": max(0, last.capacity - last.used), "watched": len(read), "days": {day.day: day.used for day in read}, "beside": [],
                     "growth": None if way is None else round(way.slope * 7), "left": left, "known": way is not None,
                     "full": today + timedelta(days=left) if left is not None else None}
    for volume in volumes(rows.values()):
        for row in volume:
            row["beside"] = [other["name"] for other in volume if other is not row]
    return sorted(rows.values(), key=lambda row: (row["left"] is None, row["left"] or 0, -row["percent"]))


def volumes(rows):
    """The pools in groups that are on one volume: of one place, exactly as large and as full."""
    groups = []
    for row in rows:
        for group in groups:
            first = group[0]
            if first["place"] == row["place"] and first["capacity"] == row["capacity"] and abs(first["used"] - row["used"]) <= row["capacity"] / 500:
                group.append(row)
                break
        else:
            groups.append([row])
    return groups


def filling():
    return [row for row in pools() if row["left"] is not None and row["left"] <= SOON]


def growth(limit=15, hosts=None, days=DAYS):
    """The VMs whose disks took the most more of their storage in the last month."""
    readings = VMSample.objects.filter(instance=OuterRef("pk"), at__gte=timezone.now() - timedelta(days=days), disk_bytes__isnull=False)
    vms = Instance.objects.filter(is_template=False, **({} if hosts is None else {"compute__in": hosts})).select_related("compute").annotate(
        first=Subquery(readings.order_by("at").values("disk_bytes")[:1]),
        since=Subquery(readings.order_by("at").values("at")[:1]),
        now=Subquery(readings.order_by("-at").values("disk_bytes")[:1])).filter(now__gt=0)
    grown = [vm for vm in vms if vm.now > vm.first]
    for vm in grown:
        vm.more = vm.now - vm.first
    return sorted(grown, key=lambda vm: -vm.more)[:limit]


# -- series a day ------------------------------------------------------------

def _day(value):
    return value.toordinal() if type(value) is date else timezone.localtime(value).date().toordinal()


def loads(field, hosts, days):
    """{host's id: {day number: mean percent}} of the hosts' samples."""
    found = {}
    for row in (HostSample.objects.filter(online=True, compute__in=hosts, at__gte=timezone.now() - timedelta(days=days), **{f"{field}__isnull": False})
                .order_by().annotate(day=TruncDay("at")).values("compute", "day").annotate(mean=Avg(field))):
        found.setdefault(row["compute"], {})[_day(row["day"])] = row["mean"]
    return found


def _weight(host, size):
    return getattr(host.sample, size, None) or 1


def together(found, hosts, size):
    """[(day number, percent)] of the hosts as one, each by its size."""
    slots = {}
    for host in hosts:
        weight = _weight(host, size)
        for day, value in found.get(host.pk, {}).items():
            total = slots.setdefault(day, [0, 0])
            total[0] += value * weight
            total[1] += weight
    return [(day, total / weight) for day, (total, weight) in sorted(slots.items())]


def busiest(field, hosts, size):
    """(percent, when) of the hosts' busiest hour together in the last month, or None."""
    slots, weights = {}, {host.pk: _weight(host, size) for host in hosts}
    for row in (HostSample.objects.filter(online=True, compute__in=hosts, at__gte=timezone.now() - timedelta(days=DAYS), **{f"{field}__isnull": False})
                .order_by().annotate(hour=TruncHour("at")).values("compute", "hour").annotate(mean=Avg(field))):
        total = slots.setdefault(row["hour"], [0, 0])
        total[0] += row["mean"] * weights[row["compute"]]
        total[1] += weights[row["compute"]]
    return max(((round(total / weight, 1), hour) for hour, (total, weight) in slots.items()), default=None)


def space_days(rows):
    """[(day number, bytes used)] and the capacity of the pools together, each volume once; a pool not read on a day is as it was before."""
    kept = [volume[0] for volume in volumes(rows)]
    days = sorted({day for row in kept for day in row["days"]})
    points, now = [], {}
    for day in days:
        now.update({index: row["days"][day] for index, row in enumerate(kept) if day in row["days"]})
        if len(now) == len(kept):  # before that it would seem to grow as each is first read
            points.append((day.toordinal(), sum(now.values())))
    return points, sum(row["capacity"] for row in kept), sum(row["used"] for row in kept)


def vm_traffic(hosts, days):
    """{host's id: {day number: Mbit/s}} that the VMs now on the hosts moved, by day."""
    found = {}
    for row in (VMSample.objects.filter(instance__compute__in=hosts, at__gte=timezone.now() - timedelta(days=days), network__isnull=False).order_by()
                .annotate(day=TruncDay("at")).values("instance__compute", "instance", "day").annotate(mean=Avg("network"))):
        slot = found.setdefault(row["instance__compute"], {})
        slot[_day(row["day"])] = slot.get(_day(row["day"]), 0) + row["mean"]
    return found


def ports(hosts, days=DAYS):
    """The hosts' physical ports that carried anything, the busiest first."""
    found, today = {}, timezone.localdate()
    for row in HostTraffic.objects.filter(compute__in=hosts, day__gt=today - timedelta(days=days)).order_by("day"):
        found.setdefault((row.compute_id, row.port), []).append(row)
    names, rows = {host.pk: host for host in hosts}, []
    for (pk, port), read in found.items():
        speed = read[-1].speed
        readings = sum(row.readings for row in read)
        way = line([(row.day.toordinal(), row.mean) for row in read])
        left = way and speed and way.reaches(speed * FULL / 100, today.toordinal(), speed / 10**5)
        peak = max(row.peak for row in read)
        rows.append({"host": names[pk], "name": port, "speed": speed, "mean": sum(row.mean * row.readings for row in read) / readings, "peak": peak,
                     "percent": round(100 * peak / speed) if speed else None, "left": left, "full": None if left is None else today + timedelta(days=left)})
    return sorted(rows, key=lambda row: (-(row["percent"] or 0), row["host"].name, row["name"]))


# -- the VMs -----------------------------------------------------------------

def sizes(hosts):
    """{VM's id: (vCPUs, KiB)} from its settings as last kept."""
    newest = SavedConfig.objects.filter(instance=OuterRef("pk")).order_by("-pk").values("xml")[:1]
    found = {}
    for pk, xml in Instance.objects.filter(is_template=False, compute__in=hosts).annotate(kept=Subquery(newest)).values_list("pk", "kept"):
        cores, memory = re.search(r"<vcpu\b[^>]*>(\d+)</vcpu>", xml or ""), re.search(r"<memory\b(?: unit=['\"]KiB['\"])?>(\d+)</memory>", xml or "")
        if cores and memory:
            found[pk] = (int(cores[1]), int(memory[1]))
    return found


def top(field, hosts, known):
    """The VMs that used the most in the last week: each with used, in cores, bytes or Mbit/s, percent of its own, and peak."""
    rows = {row["instance"]: row for row in VMSample.objects.filter(instance__compute__in=hosts, at__gte=timezone.now() - timedelta(days=7), **{f"{field}__isnull": False})
            .order_by().values("instance").annotate(mean=Avg(field), peak=Max(field))}
    vms = []
    for vm in Instance.objects.filter(pk__in=rows, is_template=False).select_related("compute"):
        row, size = rows[vm.pk], known.get(vm.pk)
        if field != "network" and not size:
            continue
        whole = {"cpu": size and size[0], "memory": size and size[1] * 1024}.get(field)
        vm.percent, vm.peak = (None if whole is None else round(row["mean"])), row["peak"]
        vm.used, vm.whole = row["mean"] if whole is None else whole * row["mean"] / 100, whole
        vms.append(vm)
    return sorted(vms, key=lambda vm: -vm.used)[:TOP]


def vm_days(days, **chosen):
    """{VM's id: {"cpu", "memory", "disk", "network", "io", "ms": [(day number, value)]}}: means in percent, Mbit/s, MB/s and milliseconds, and the most
    bytes its disks took."""
    found = {}
    for row in (VMSample.objects.filter(at__gte=timezone.now() - timedelta(days=days), **chosen).order_by().annotate(day=TruncDay("at")).values("instance", "day")
                .annotate(cpu=Avg("cpu"), own=Avg("memory"), held=Avg("held"), disk=Max("disk_bytes"), network=Avg("network"), io=Avg("disk_io"), ms=Avg("disk_ms")).order_by("day")):
        slot = found.setdefault(row["instance"], {"cpu": [], "memory": [], "disk": [], "network": [], "io": [], "ms": []})
        row["memory"] = row["held"] if row["own"] is None else row["own"]  # what the host holds, of a guest that reports none
        for key, points in slot.items():
            if row[key] is not None:
                points.append((_day(row["day"]), row[key]))
    return found


# how a VM's figures are looked at: (limit, growth a day that is none, the most there is, decimals, unit, title)
VM_LOOKS = {"cpu": (FULL, 0.05, 100, 1, "%", gettext_lazy("CPU")), "memory": (FULL, 0.05, 100, 1, "%", gettext_lazy("Memory")),
            "disk": (None, 0, None, 0, "bytes", gettext_lazy("Space its disks take")), "network": (None, 0, None, 3, "Mbit/s", gettext_lazy("Network"))}
DISK_LOOKS = {"io": (None, 0, None, 2, "MB/s", gettext_lazy("Disk I/O")), "ms": (None, 0, None, 2, "ms", gettext_lazy("Disk response"))}


def peaks(vms):
    """{VM's id: {"cpu", "memory", "network": its highest reading of the last week}}"""
    return {row["instance"]: {"cpu": row["cpu"], "memory": row["held"] if row["own"] is None else row["own"], "network": row["network"]}
            for row in VMSample.objects.filter(instance__in=vms, at__gte=timezone.now() - timedelta(days=7)).order_by().values("instance").annotate(
                cpu=Max("cpu"), own=Max("memory"), held=Max("held"), network=Max("network"))}


def vm_hours(vm, field):
    """(value, when) of the VM's busiest hour in the last month, or None."""
    return max(((row["mean"], row["hour"]) for row in VMSample.objects.filter(instance=vm, at__gte=timezone.now() - timedelta(days=DAYS), **{f"{field}__isnull": False})
                .order_by().annotate(hour=TruncHour("at")).values("hour").annotate(mean=Avg(field))), default=None)


def vm_rows(hosts, days, group=None):
    """(the VMs of the hosts, or of a VM group, with what each figure leads to, those short of something first; their figures by day)."""
    chosen = {"instance__compute__in": hosts, "instance__is_template": False}
    if group is not None:
        chosen["instance__vm_group"] = group
    found, vms = vm_days(days, **chosen), []
    known = sizes(hosts)
    for vm in Instance.objects.filter(pk__in=found).select_related("compute").order_by("name"):
        vm.looks = {key: look(found[vm.pk][key], *VM_LOOKS[key][:4])[0] for key in VM_LOOKS}
        vm.left = min((seen["left"] for seen in vm.looks.values() if seen["left"] is not None), default=None)
        vm.size = known.get(vm.pk)
        vms.append(vm)
    return sorted(vms, key=lambda vm: (vm.left is None, vm.left or 0, vm.name.casefold())), found


def _own(vm, key):
    """What the VM was given of the figure: cores or bytes; None where it was given no part, or that is not known."""
    return vm.size and {"cpu": vm.size[0], "memory": vm.size[1] * 1024}.get(key)


def vm_total(vms, found, key):
    """[(day number, value)] of the VMs together: cores, bytes or Mbit/s. Disks not read on a day, as of a VM that is off, are as they were before."""
    slots, last = {}, {}
    for vm in vms:
        whole = _own(vm, key)
        if key in ("cpu", "memory") and not whole:
            continue
        for day, value in found[vm.pk][key]:
            slots.setdefault(day, {})[vm.pk] = value * whole / 100 if whole else value
    points = []
    for day in sorted(slots):
        last = {**last, **slots[day]} if key == "disk" else slots[day]
        points.append((day, sum(last.values())))
    return points


# -- the report --------------------------------------------------------------

def _month(day):
    return round(1000 * datetime.combine(date.fromordinal(day), time(12), timezone.get_current_timezone()).timestamp())


def look(points, limit, least, ceiling=None, digits=1):
    """What the points lead to: {watched, known, now, mean, growth (a week), left, full, soonest, ahead: what is expected in 30, 90 and 180 days, and
    the chart's lines}. limit: when it counts as full; least: growth a day that is none; ceiling: more is not possible."""
    today = timezone.localdate()
    way = line(points)
    found = {"watched": len(points), "known": way is not None, "now": points[-1][1] if points else None,
             "mean": sum(value for _day, value in points) / len(points) if points else None,
             "growth": way and way.slope * 7, "left": None, "full": None, "soonest": None, "ahead": [], "limit": limit}
    chart = {"past": [[_month(day), round(value, digits)] for day, value in points], "ahead": [], "low": [], "high": []}
    if way:
        def held(value):
            return max(0, value if ceiling is None else min(ceiling, value))

        start = points[-1][0]
        if limit is not None:
            found["left"] = way.reaches(limit, today.toordinal(), least)
            found["full"] = today + timedelta(days=found["left"]) if found["left"] is not None else None
            # the first day it may well be there
            found["soonest"] = next((date.fromordinal(day) for day in range(start, start + 366, 3) if way.at(day) + way.give(day) >= limit), None)
        ahead = max(30, min(180, 3 * (points[-1][0] - points[0][0])))
        for day in sorted({*range(start, start + ahead, max(1, ahead // 40)), start + ahead}):
            chart["ahead"].append([_month(day), round(held(way.at(day)), digits)])
            chart["low"].append([_month(day), round(held(way.at(day) - way.give(day)), digits)])
            chart["high"].append([_month(day), round(held(way.at(day) + way.give(day)), digits)])
        for days in (30, 90, 180):
            day = today.toordinal() + days
            found["ahead"].append({"days": days, "value": held(way.at(day)), "low": held(way.at(day) - way.give(day)), "high": held(way.at(day) + way.give(day)),
                                   "over": limit is not None and way.at(day) >= limit})
    return found, chart


def _links(resource, names, days, host=None, **more):
    query = {key: name for (key, _of), name in zip(KEYS, names)}
    if host:
        query["host"] = host.pk
    query.update({key: value for key, value in more.items() if value is not None})
    if days != DAYS:
        query["days"] = days
    return reverse("forecast", args=[resource]) + (f"?{urlencode(query)}" if query else "")


def parts_of(hosts, names):
    """[(name, hosts)] one level below the names; hosts of a cluster one by one."""
    if len(names) == len(KEYS):
        return [(host.name, [host]) for host in hosts]
    _key, of = KEYS[len(names)]
    found = {}
    for host in hosts:
        found.setdefault(of(host), []).append(host)
    return sorted(found.items(), key=lambda item: item[0].casefold())


def _loaded(resource, hosts, days, found, field, size):
    points = together(found, hosts, size)
    seen, chart = look(points, FULL, 0.03, 100)
    live = [host for host in hosts if host.fresh and host.sample.online and getattr(host.sample, field) is not None]
    whole = [_weight(host, size) for host in live]
    seen["now"] = sum(getattr(host.sample, field) * weight for host, weight in zip(live, whole)) / sum(whole) if live else None
    return seen, chart


def _spare(host):
    """Whether its cluster is to do without a host: one for high availability."""
    cluster = Cluster.of(host)
    return bool(cluster) and cluster.goal == Cluster.ALL


def report(resource, hosts, names, chosen, days):
    """What the page shows of the hosts: the forecast, its numbers, its parts and its largest VMs."""
    level = {"resource": resource, "hosts": hosts, "unit": "%"}
    known = sizes(hosts) if resource != "storage" else {}
    if resource in ("processors", "memory"):
        field, size = ("cpu", "cores") if resource == "processors" else ("memory", "ram")
        found = loads(field, hosts, days)
        level["seen"], level["chart"] = _loaded(resource, hosts, days, found, field, size)
        level["busiest"] = busiest(field, hosts, size)
        whole = [getattr(host.sample, size) for host in hosts if host.sample and getattr(host.sample, size)]
        level["size"] = sum(whole)
        on = set(Instance.objects.filter(pk__in=known).exclude(running_id="").values_list("pk", flat=True))
        given = sum(known[pk][0] if resource == "processors" else known[pk][1] * 1024 for pk in on)
        level["given"], level["ratio"] = given, given / level["size"] if level["size"] else None
        now = level["seen"]["now"]
        if chosen is None and len(names) == len(KEYS) and len(whole) > 1 and len(whole) == len(hosts) and now is not None and _spare(hosts[0]):
            level["without"] = now * sum(whole) / (sum(whole) - max(whole))  # what the others would have if the largest failed
        level["vms"] = top(field, hosts, known)
        parts = [(name, members, _loaded(resource, members, days, found, field, size)[0]) for name, members in parts_of(hosts, names)] if chosen is None else []
    elif resource == "storage":
        rows = pools(hosts, days)
        points, capacity, used = space_days(rows)
        level.update(unit="bytes", size=capacity, pools=rows, vms=growth(TOP, hosts, days))
        level["seen"], level["chart"] = look(points, capacity or None, capacity / 10**5, None, 0)
        level["seen"]["now"] = used if rows else None
        for row in rows:
            row["url"] = _links("storage", (), days, row["host"], pool=row["name"])
        if len(rows) <= CHARTS:
            level["charts"] = [{"key": f"pool-{number}", "pool": row, **_pool_look(row)} for number, row in enumerate(rows)]
        level["percent"] = round(100 * used / capacity) if capacity else None
        parts = []
        for name, members in parts_of(hosts, names) if chosen is None else []:
            own = {host.pk for host in members}
            part_points, part_capacity, part_used = space_days([row for row in rows if own & {host.pk for host in row["hosts"]}])
            seen = look(part_points, part_capacity or None, part_capacity / 10**5, None, 0)[0]
            seen.update(now=part_used if part_capacity else None, size=part_capacity, percent=round(100 * part_used / part_capacity) if part_capacity else None)
            parts.append((name, members, seen))
    else:
        found = vm_traffic(hosts, days)
        def total(members):
            slots = {}
            for host in members:
                for day, value in found.get(host.pk, {}).items():
                    slots[day] = slots.get(day, 0) + value
            return sorted(slots.items())

        level["unit"], level["ports"] = "Mbit/s", ports(hosts, days)
        level["seen"], level["chart"] = look(total(hosts), None, 0, None, 3)
        level["vms"] = top("network", hosts, known)
        parts = [(name, members, look(total(members), None, 0, None, 3)[0]) for name, members in parts_of(hosts, names)] if chosen is None else []
        fullest = {}
        for row in level["ports"]:
            fullest.setdefault(row["host"].pk, row)
        for _name, members, seen in parts:
            seen["port"] = max((fullest[host.pk] for host in members if host.pk in fullest), key=lambda row: row["percent"] or 0, default=None)
    level["parts"] = [{"name": name or _("Default"), "seen": seen, "hosts": len(members), "fresh": sum(host.fresh and host.sample.online for host in members),
                       "url": _links(resource, names, days, members[0]) if len(names) == len(KEYS) else _links(resource, (*names, name), days)} for name, members, seen in parts]
    return level


def _pool_look(row):
    seen, chart = look([(day.toordinal(), used) for day, used in row["days"].items()], row["capacity"], row["capacity"] / 10**5, None, 0)
    return {"seen": seen, "chart": {"unit": "bytes", "limit": row["capacity"], **chart}}


def vm_report(resource, vms, found, parts):
    """The VMs together, their numbers, and each for the table: of processors, memory, storage or network."""
    key = VM_KEYS[resource]
    unit, digits = {"cpu": ("cores", 3), "memory": ("bytes", 0), "disk": ("bytes", 0), "network": ("Mbit/s", 3)}[key]
    seen, chart = look(vm_total(vms, found, key), None, 0, None, digits)
    on = [vm for vm in vms if vm.running_id]
    given = sum(_own(vm, key) or 0 for vm in on) if key in ("cpu", "memory") else None
    high = peaks(vms) if key != "disk" else {}
    for vm in vms:
        own, mine = _own(vm, key), vm.looks[key]
        vm.seen, vm.own, vm.peak = mine, own, high.get(vm.pk, {}).get(key)
        vm.used = None if mine["now"] is None else mine["now"] * own / 100 if own else mine["now"] if key in ("disk", "network") else None
        vm.later = next((row["value"] for row in mine["ahead"] if row["days"] == 90), None)
        vm.fullest = max(vm.guest_file_systems, key=lambda row: row["percent"], default=None) if key == "disk" else None
    order = (lambda vm: (vm.seen["left"] is None, vm.seen["left"] or 0, -(vm.used or 0))) if key in ("cpu", "memory") else (lambda vm: -(vm.used or 0))
    return {"key": key, "unit": unit, "seen": seen, "chart": {"unit": unit, "limit": None, **chart}, "given": given, "on": len(on), "vms": sorted(vms, key=order),
            "percent": round(100 * seen["now"] / given) if given and seen["now"] is not None else None,
            "short": sum(vm.seen["left"] is not None and vm.seen["left"] <= SOON for vm in vms),
            "parts": [{**part, "seen": look(vm_total(part["vms"], found, key), None, 0, None, digits)[0], "count": len(part["vms"])} for part in parts]}


LEVELS = (gettext_lazy("Organization"), gettext_lazy("Site"), gettext_lazy("Cluster"), gettext_lazy("Host"))


def _place_asked(request):
    """(the hosts, the names down to them, the chosen host or None) of the address."""
    from .dashboard import latest

    everything, chosen = latest(), None
    if (key := request.GET.get("host", "")).isdecimal():
        chosen = next((host for host in everything if str(host.pk) == key), None)
        if chosen is None:
            raise Http404
    names = tuple(of(chosen) for _key, of in KEYS) if chosen else scope(request)
    hosts = [chosen] if chosen else within(everything, names)
    if names and not hosts:
        raise Http404
    return hosts, names, chosen


def _trail(resource, names, days):
    return [{"name": _("Everything"), "url": _links(resource, (), days)}] + [
        {"name": name or _("Default"), "url": _links(resource, names[:index + 1], days)} for index, name in enumerate(names)]


def _page(resource, days, link):
    """What every page of the forecast has: the two kinds, the resources and the ranges. link(resource, days): the same place there."""
    logical = resource in LOGICAL
    other = {"vms": "processors"}.get(resource, resource[3:]) if logical else f"vm-{resource}"
    kinds = [{"title": _("Physical"), "about": _("Hosts and storage"), "icon": "hdd-stack", "on": not logical, "url": link(other if logical else resource, days)},
             {"title": _("Logical"), "about": _("Virtual machines"), "icon": "pc-display", "on": logical, "url": link(resource if logical else other, days)}]
    return {"tab": "forecast", "resource": resource, "title": (LOGICAL if logical else RESOURCES)[resource], "kinds": kinds, "days": days, "least": LEAST, "full": FULL,
            "tabs": [{"slug": slug, "title": title, "url": link(slug, days)} for slug, title in (LOGICAL if logical else RESOURCES).items()],
            "ranges": [{"days": number, "url": link(resource, number)} for number in RANGES]}


@never_cache
@superuser_only
@require_GET
def forecast(request, resource="processors"):
    days = int(text) if (text := request.GET.get("days", "")) in map(str, RANGES) else DAYS
    if resource in LOGICAL:
        return _vm(request, resource, days) if "vm" in request.GET else _logical(request, resource, days)
    if resource not in RESOURCES:
        raise Http404
    hosts, names, chosen = _place_asked(request)
    if resource == "storage" and chosen and "pool" in request.GET:
        return _pool(request, chosen, names, days)
    level, trail = report(resource, hosts, names, chosen, days), _trail(resource, names, days)
    if chosen:
        trail.append({"name": chosen.name, "url": ""})
    return render(request, "forecast.html", {
        **_page(resource, days, lambda slug, number: _links(slug, () if chosen else names, number, chosen)), "level": level, "trail": trail, "chosen": chosen,
        "export": reverse("export_usage") + "?" + urlencode({**{key: name for (key, _of), name in zip(KEYS, names)}, "days": days}),
        "part_title": LEVELS[len(names)], "last_level": len(names) == len(KEYS), "here": trail[-1]["name"],
        "chart": {"unit": level["unit"], "limit": level["seen"]["limit"], **level["chart"]}})


def _pool(request, host, names, days):
    """One storage pool: its space, and where it leads."""
    row = next((row for row in pools(None, days) if row["name"] == request.GET["pool"] and host in row["hosts"]), None)
    if row is None:
        raise Http404
    trail = [*_trail("storage", names, days), {"name": host.name, "url": _links("storage", (), days, host)}, {"name": row["name"], "url": ""}]
    page = _page("storage", days, lambda slug, number: _links(slug, (), number, host, pool=row["name"] if slug == "storage" else None))
    return render(request, "forecast_pool.html", {**page, "trail": trail, "pool": row, **_pool_look(row)})


def _logical(request, resource, days):
    """The VMs of a place: all their figures in one table, or one of them with its numbers."""
    hosts, names, chosen = _place_asked(request)
    group = request.GET.get("group") if len(names) == len(KEYS) and not chosen else None
    vms, found = vm_rows(hosts, days, group)
    trail, members = _trail(resource, names, days), {}
    if chosen or group is not None:
        trail.append({"name": chosen.name if chosen else group or _("No group"), "url": ""})
    else:  # below a cluster come its VM groups: its hosts are the physical side
        for vm in vms:
            members.setdefault(vm.vm_group if len(names) == len(KEYS) else KEYS[len(names)][1](vm.compute), []).append(vm)
    last = len(names) == len(KEYS)
    parts = [{"name": name or (_("No group") if last else _("Default")), "vms": own, "url": _links(resource, names, days, group=name) if last else _links(resource, (*names, name), days)}
             for name, own in sorted(members.items(), key=lambda item: item[0].casefold())]
    for vm in vms:
        vm.url = _links(resource, (), days, vm=vm.pk)
    return render(request, "forecast_logical.html", {
        **_page(resource, days, lambda slug, number: _links(slug, () if chosen else names, number, chosen, group=group if slug in LOGICAL else None)),
        "level": {"vms": vms, "parts": parts} if resource == "vms" else vm_report(resource, vms, found, parts), "trail": trail, "chosen": chosen,
        "part_title": _("VM group") if last else LEVELS[len(names)], "here": trail[-1]["name"]})


def _vm(request, resource, days):
    """What one VM's CPU, memory, disks and network lead to: all at a glance, or one with its details."""
    key = request.GET["vm"]
    vm = Instance.objects.filter(pk=key, is_template=False).select_related("compute").first() if key.isdecimal() and len(key) < 18 else None
    if vm is None:
        raise Http404
    host, found = vm.compute, vm_days(days, instance=vm).get(vm.pk, {})
    names = tuple(of(host) for _key, of in KEYS)
    vm.size, figures, facts = sizes([host]).get(vm.pk), [], []
    figure = VM_KEYS.get(resource)
    for name in VM_LOOKS if figure is None else ("disk", "io", "ms") if figure == "disk" else (figure,):
        limit, least, ceiling, digits, unit, title = {**VM_LOOKS, **DISK_LOOKS}[name]
        seen, chart = look(found.get(name, []), limit, least, ceiling, digits)
        figures.append({"key": name, "title": title, "unit": unit, "seen": seen, "chart": {"unit": unit, "limit": limit, **chart}})
    if figure:
        facts = _vm_facts(vm, figure, figures[0])
    trail = [*_trail(resource, names, days), {"name": vm.vm_group or _("No group"), "url": _links(resource, names, days, group=vm.vm_group)}, {"name": vm.name, "url": ""}]
    return render(request, "forecast_vm.html", {
        **_page(resource, days, lambda slug, number: _links(slug, (), number, vm=vm.pk) if slug in LOGICAL else _links(slug, (), number, host)),
        "vm": vm, "figures": figures, "facts": facts, "trail": trail, "cores": vm.size and vm.size[0], "memory": vm.size and vm.size[1] * 1024,
        "file_systems": vm.guest_file_systems if figure in (None, "disk") else (), "figure": figure})


def _vm_facts(vm, key, figure):
    """[{title, value, unit, note}] about the figure of the VM, beside its line."""
    seen, own, sample = figure["seen"], _own(vm, key), vm.compute_id and HostSample.objects.filter(compute=vm.compute_id, online=True).order_by("-at").first()
    facts = [{"title": _("Now"), "value": seen["now"], "unit": figure["unit"], "note": _("on its last day")}]
    if own and seen["now"] is not None:
        facts.append({"title": _("Used"), "value": seen["now"] * own / 100, "unit": "cores" if key == "cpu" else "bytes", "note": _("of what it was given")})
    if own:
        whole = sample and (sample.cores if key == "cpu" else sample.ram)
        facts.append({"title": _("Given"), "value": own, "unit": "cores" if key == "cpu" else "bytes",
                      "note": _("%(percent)s%% of its host") % {"percent": round(100 * own / whole)} if whole else ""})
    facts.append({"title": _("Mean"), "value": seen["mean"], "unit": figure["unit"], "note": _("of all days shown")})
    if key != "disk":
        field = "held" if key == "memory" and not VMSample.objects.filter(instance=vm, memory__isnull=False).exists() else key
        if hour := vm_hours(vm, field):
            facts.append({"title": _("Busiest hour"), "value": hour[0], "unit": figure["unit"], "at": hour[1]})
        if (peak := peaks([vm]).get(vm.pk, {}).get(key)) is not None:
            facts.append({"title": _("Highest"), "value": peak, "unit": figure["unit"], "note": _("of the last 7 days")})
    return facts


@superuser_only
def storage(_request):
    """Where it was before it became one of four."""
    return redirect("forecast", "storage")
