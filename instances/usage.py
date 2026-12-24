"""The VMs' use over time and their hosts' storage pools per day, kept by the monitor for the
Performance tab, the comparison of VMs and the storage forecast."""
import time
from math import ceil
from datetime import datetime, timedelta, timezone as utc

from django.db import transaction
from django.db.models import Avg, Count, Max, Min
from django.db.models.functions import TruncDay, TruncHour
from django.utils import timezone
from django.utils.translation import gettext as _
from libvirt import VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE, libvirtError
from lxml import etree

from molnheim.common_tags import binary_size, percent

from .disk_io import rate
from .models import PoolSample, VMSample

METRICS = ("cpu", "memory", "disk_io", "network")
HOURS = (24, 168, 720, 8760)
POINTS = 400  # a series is thinned to about as many

_last = {}  # the worker's previous counters of each VM: {uuid: (time, cpu ns, {disk: bytes}, {card: bytes})}


def _devices(values, kind, first, second):
    """{device: bytes both ways} of getAllDomainStats' numbered records."""
    found = {}
    for i in range(values.get(f"{kind}.count") or 0):
        one, two = values.get(f"{kind}.{i}.{first}.bytes"), values.get(f"{kind}.{i}.{second}.bytes")
        if one is not None and two is not None:
            found[values.get(f"{kind}.{i}.name", i)] = one + two
    return found


def note(vm, values, free, now=None):
    """Keeps a reading of the running VM; free: the share of its memory the guest reports free, or None."""
    now = time.monotonic() if now is None else now
    cpu, cores = values.get("cpu.time"), values.get("vcpu.current")
    disks, cards = _devices(values, "block", "rd", "wr"), _devices(values, "net", "rx", "tx")
    before, _last[vm.uuid] = _last.get(vm.uuid), (now, cpu, disks, cards)
    sizes = [values[key] for i in range(values.get("block.count") or 0) if (key := f"block.{i}.physical") in values]
    use = {"memory": None if free is None else round(100 - free, 1), "disk_bytes": sum(sizes) if sizes else None}
    if before:
        seconds = now - before[0]
        if cores and cpu is not None and before[1] is not None and cpu >= before[1] and 0 < seconds <= 900:
            use["cpu"] = round(min(100, (cpu - before[1]) / seconds / cores / 1e7), 1)
        use["disk_io"] = rate(before[2], disks, seconds)
        moved = rate(before[3], cards, seconds)
        use["network"] = None if moved is None else round(moved * 8, 3)
    if any(value is not None for value in use.values()):
        VMSample.objects.create(instance=vm, at=timezone.now(), **use)


def current(vms):
    """{VM's id: what the VM list shows of its use}: its last reading, of the last 15 minutes, for those that run."""
    running = {vm.pk: vm for vm in vms if vm.info and len(vm.info) >= 4 and vm.info[0] in (1, 2)}
    found = {}
    for sample in VMSample.objects.filter(instance__in=running, level=VMSample.RAW, at__gte=timezone.now() - timedelta(minutes=15)).order_by("at"):
        size = running[sample.instance_id].info[2] * 1024
        found[sample.instance_id] = {
            "cpu": sample.cpu, "cpu_text": None if sample.cpu is None else percent(round(sample.cpu)),
            "memory": sample.memory, "memory_text": None if sample.memory is None else _("%(used)s of %(size)s") % {
                "used": binary_size(size * sample.memory / 100), "size": binary_size(size)}}
    return found


@transaction.atomic
def retain(now):
    """Averages the older readings: each step's day is made once, as its last one passes."""
    VMSample.objects.filter(at__lt=now - timedelta(days=365)).delete()
    PoolSample.objects.filter(day__lt=(now - timedelta(days=365)).date()).delete()
    for level, days, bucket in ((VMSample.RAW, 7, TruncHour), (VMSample.HOURLY, 60, TruncDay)):
        cutoff = timezone.localtime(now - timedelta(days=days)).replace(minute=0, second=0, microsecond=0)
        if bucket is TruncDay:
            cutoff = cutoff.replace(hour=0)
        old = VMSample.objects.filter(level=level, at__lt=cutoff)
        means = list(old.order_by().values("instance", bucket=bucket("at")).annotate(
            **{f"mean_{key}": Avg(key) for key in METRICS}, size=Max("disk_bytes")))
        if means:
            VMSample.objects.bulk_create([
                VMSample(instance_id=row["instance"], at=row["bucket"], level=level + 1, disk_bytes=row["size"],
                         **{key: row[f"mean_{key}"] for key in METRICS}) for row in means], batch_size=500)
            old.delete()


def series(vm, hours, now=None):
    """[[ms since 1970, cpu, memory, disk I/O, network]] of the last hours, averaged to about POINTS."""
    now = now or timezone.now()
    start = now - timedelta(hours=hours)
    step = hours * 3600 / POINTS
    buckets = {}
    for at, *values in VMSample.objects.filter(instance=vm, at__gte=start).order_by("at").values_list("at", *METRICS).iterator():
        buckets.setdefault(int((at - start).total_seconds() // step), []).append((at.timestamp(), *values))
    result = []
    for rows in buckets.values():
        columns = [[value for value in column if value is not None] for column in zip(*rows)]
        result.append([round(1000 * sum(columns[0]) / len(columns[0]))]
                      + [round(sum(column) / len(column), 2) if column else None for column in columns[1:]])
    return result


def note_pools(host):
    """The space of the host's active pools today. libvirt measures a pool when it is refreshed: once a day here."""
    today = timezone.localdate()
    seen = set(PoolSample.objects.filter(compute=host, day=today).values_list("name", flat=True))
    for pool in host.connection.listAllStoragePools(VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE):
        try:
            name = pool.name()
            if name not in seen:
                try:
                    pool.refresh(0)
                except libvirtError:
                    pass  # a volume of it is being made or copied: as last measured
            _state, capacity, used, _available = pool.info()
        except libvirtError:
            continue
        if capacity:
            PoolSample.objects.update_or_create(compute=host, name=name, day=today,
                                                defaults={"capacity": capacity, "used": used})


def oldest_snapshot(domain):
    """When the VM's oldest snapshot was taken, or None without one."""
    if not domain.snapshotNum(0):
        return None
    times = []
    for snap in domain.listAllSnapshots(0):
        try:
            times.append(int(etree.fromstring(snap.getXMLDesc(0)).findtext("creationTime")))
        except (libvirtError, TypeError, ValueError):
            continue  # deleted meanwhile
    return datetime.fromtimestamp(min(times), utc.utc) if times else None


SIZING_DAYS, SEEN_DAYS = 30, 14


def smaller(vm, now=None):
    """What a month of readings says would do for the VM: {key: (its highest use in percent, what would do, what
    it has)}, of its vCPUs and its memory in MiB. Of the last SIZING_DAYS days, when they reach SEEN_DAYS back;
    the highest reading decides, not the mean."""
    now = now or timezone.now()
    rows = VMSample.objects.filter(instance=vm, at__gte=now - timedelta(days=SIZING_DAYS), level__lt=VMSample.DAILY)
    seen = rows.aggregate(first=Min("at"), n=Count("pk"), cpu=Max("cpu"), memory=Max("memory"))
    if not seen["n"] or seen["n"] < 200 or now - seen["first"] < timedelta(days=SEEN_DAYS):
        return {}
    found = {}
    root = etree.fromstring(vm.inst_xml)
    vcpus, memory = int(root.findtext("vcpu")), int(root.findtext("memory")) // 1024
    if seen["cpu"] is not None and vcpus > 2 and seen["cpu"] < 25:
        enough = max(2, ceil(vcpus * seen["cpu"] / 50))  # its peak at half of what it would have
        if enough < vcpus:
            found["oversized-cpu"] = ceil(seen["cpu"]), enough, vcpus
    if seen["memory"] is not None and memory >= 2048 and seen["memory"] < 40:
        enough = max(1024, ceil(memory * seen["memory"] / 60 / 512) * 512)
        if enough < memory:
            found["oversized-memory"] = ceil(seen["memory"]), enough, memory
    return found


def sizing(vm, now=None):
    """smaller() as tuning's checks: (key, value, tab, text)."""
    for key, (peak, enough, has) in smaller(vm, now).items():
        values = {"peak": peak, "enough": enough, "now": has}
        if key == "oversized-cpu":
            yield key, str(has), "processor", _(
                "Its CPU use never passed %(peak)d%% in the last month: %(enough)d of its %(now)d vCPUs would do. Fewer vCPUs are "
                "easier for the host to schedule.") % values
        else:
            yield key, str(has), "processor", _(
                "The guest never used more than %(peak)d%% of its memory in the last month: %(enough)d MiB of its %(now)d would do. Leave it "
                "if the guest keeps files in memory, as a database does.") % values
