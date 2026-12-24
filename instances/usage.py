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
from libvirt import VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE, VIR_DOMAIN_AFFECT_LIVE, libvirtError
from lxml import etree

from molnheim.common_tags import binary_size, percent, rate as rate_text

from .disk_io import MAX_WINDOW, REQUESTS, TIMES, rate, wait
from .models import PoolSample, VMSample

METRICS = ("cpu", "memory", "disk_io", "network", "disk_ms")
KEPT = (*METRICS, "held")
GUEST_PERIOD = 10  # seconds between a guest's reports of its memory
HOURS = (24, 168, 720, 8760)
POINTS = 400  # a series is thinned to about as many

_last = {}  # the worker's previous counters of each VM: {uuid: (time, cpu ns, {disk: bytes}, {card: bytes})}


def _devices(values, kind, first, second, what="bytes"):
    """{device: bytes, or another counter, both ways} of getAllDomainStats' numbered records."""
    found = {}
    for i in range(values.get(f"{kind}.count") or 0):
        one, two = values.get(f"{kind}.{i}.{first}.{what}"), values.get(f"{kind}.{i}.{second}.{what}")
        if one is not None and two is not None:
            found[values.get(f"{kind}.{i}.name", i)] = one + two
    return found


def ask_for_memory(domain, xml):
    """Has QEMU ask the running guest for the memory it uses. Without a period it never does, and only few tools
    give a VM one. For this run of the VM alone: its settings stay as they are."""
    balloon = etree.fromstring(xml).find("devices/memballoon")
    if balloon is None or not balloon.get("model", "").startswith("virtio") or balloon.find("stats") is not None:
        return False
    domain.setMemoryStatsPeriod(GUEST_PERIOD, VIR_DOMAIN_AFFECT_LIVE)
    return True


def note(vm, values, free, now=None):
    """Keeps a reading of the running VM; free: the share of its memory the guest reports free, or None."""
    now = time.monotonic() if now is None else now
    cpu, cores = values.get("cpu.time"), values.get("vcpu.current")
    disks, cards = _devices(values, "block", "rd", "wr"), _devices(values, "net", "rx", "tx")
    waits = tuple(_devices(values, "block", "rd", "wr", keys[0].partition(".")[2]) for keys in (REQUESTS, TIMES))
    before, _last[vm.uuid] = _last.get(vm.uuid), (now, cpu, disks, cards, waits)
    sizes = [values[key] for i in range(values.get("block.count") or 0) if (key := f"block.{i}.physical") in values]
    use = {"memory": None if free is None else round(100 - free, 1), "disk_bytes": sum(sizes) if sizes else None}
    size, held = values.get("balloon.current"), values.get("balloon.rss")
    if size and held:
        use["held"] = round(min(100, 100 * held / size), 1)  # QEMU's own memory comes on top of the guest's
    if before:
        seconds = now - before[0]
        if cores and cpu is not None and before[1] is not None and cpu >= before[1] and 0 < seconds <= 900:
            use["cpu"] = round(min(100, (cpu - before[1]) / seconds / cores / 1e7), 1)
        use["disk_io"] = rate(before[2], disks, seconds)
        use["disk_ms"] = wait(before[4], waits) if 0 < seconds <= MAX_WINDOW else None
        moved = rate(before[3], cards, seconds)
        use["network"] = None if moved is None else round(moved * 8, 3)
    if any(value is not None for value in use.values()):
        VMSample.objects.create(instance=vm, at=timezone.now(), **use)


def speed(value):
    """What disks read and write, in the unit that says it with a figure or more."""
    return f"{rate_text(value)} MB/s" if value >= 1 else f"{round(1000 * value)} kB/s"


def current(vms):
    """{VM's id: what the VM list shows of its use}: its last readings, of the last 15 minutes, for those that run.
    Of each value its own last one: what is counted between two readings is missing in the first after the worker started."""
    running = {vm.pk: vm for vm in vms if vm.info and len(vm.info) >= 4 and vm.info[0] in (1, 2)}
    found = {}
    for sample in VMSample.objects.filter(instance__in=running, level=VMSample.RAW, at__gte=timezone.now() - timedelta(minutes=15)).order_by("at"):
        use = found.setdefault(sample.instance_id, {"cpu": None, "cpu_text": None, "memory": None, "memory_text": None, "memory_note": "",
                                                    "disk": None, "disk_text": None, "disk_more": ""})
        if sample.cpu is not None:
            use.update(cpu=sample.cpu, cpu_text=percent(round(sample.cpu)))
        memory = sample.held if sample.memory is None else sample.memory
        if memory is not None:
            size = running[sample.instance_id].info[2] * 1024
            use.update(memory=memory, memory_text=binary_size(size * memory / 100),
                       memory_note=_("Held on the host: the guest does not report its own memory use.") if sample.memory is None else "")
        if sample.disk_io is not None:
            use.update(disk=sample.disk_io, disk_text=speed(sample.disk_io),
                       disk_more="" if sample.disk_ms is None else f"{rate_text(sample.disk_ms)} ms")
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
            **{f"mean_{key}": Avg(key) for key in KEPT}, size=Max("disk_bytes")))
        if means:
            VMSample.objects.bulk_create([
                VMSample(instance_id=row["instance"], at=row["bucket"], level=level + 1, disk_bytes=row["size"],
                         **{key: row[f"mean_{key}"] for key in KEPT}) for row in means], batch_size=500)
            old.delete()


def series(vm, hours, now=None):
    """[[ms since 1970, cpu, memory, disk I/O, network, disk response time]] of the last hours, averaged to about POINTS."""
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
    if host.works_on_disks:
        return  # a refresh would wait for what is being written: at a later pass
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


def peaks(vm, now=None):
    """(CPU, memory): the VM's highest use of the two in percent in the last SIZING_DAYS days, when its readings reach
    SEEN_DAYS back; the highest reading decides, not the mean."""
    now = now or timezone.now()
    rows = VMSample.objects.filter(instance=vm, at__gte=now - timedelta(days=SIZING_DAYS), level__lt=VMSample.DAILY)
    seen = rows.aggregate(first=Min("at"), n=Count("pk"), cpu=Max("cpu"), memory=Max("memory"))
    if not seen["n"] or seen["n"] < 200 or now - seen["first"] < timedelta(days=SEEN_DAYS):
        return None, None
    return seen["cpu"], seen["memory"]


def enough(vm, key):
    """(its highest use in percent, what would do, what it has) of the VM's vCPUs (oversized-cpu) or its memory in MiB; None
    without a month of readings."""
    cpu, memory = peaks(vm)
    root = etree.fromstring(vm.inst_xml)
    if key == "oversized-cpu":
        has = int(root.findtext("vcpu"))
        return None if cpu is None else (ceil(cpu), max(2, ceil(has * cpu / 50)), has)  # its peak at half of what it would have
    has = int(root.findtext("memory")) // 1024
    return None if memory is None else (ceil(memory), max(1024, ceil(has * memory / 60 / 512) * 512), has)


def oversized_text(vm, key):
    found = enough(vm, key)
    if found is None or found[1] >= found[2]:
        return ""
    values = dict(zip(("peak", "enough", "now"), found))
    if key == "oversized-cpu":
        return _("Its CPU use never passed %(peak)d%% in the last month: %(enough)d of its %(now)d vCPUs would do. Fewer vCPUs are "
                 "easier for the host to schedule.") % values
    return _("The guest never used more than %(peak)d%% of its memory in the last month: %(enough)d MiB of its %(now)d would do. Leave it "
             "if the guest keeps files in memory, as a database does.") % values
