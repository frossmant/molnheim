"""What a host's virtual machines read and write together, from libvirt's counters."""
import hashlib
import time

import libvirt

from vrtManager.domstats import domain_stats

MAX_WINDOW = 15 * 60  # seconds: an older reading is no start for an average


def counters(wvm, busy=()):
    """{VM and disk: bytes read and written since the VM started} of the running VMs.
    One busy with a job, of the panel's (busy: their UUIDs) or another, is left out: its answer could take as long as the job."""
    records = domain_stats(
        wvm, libvirt.VIR_DOMAIN_STATS_BLOCK, busy,
        libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_RUNNING | libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_NOWAIT)
    found = {}
    for domain, values in records:
        for i in range(values.get("block.count", 0)):
            name, read, written = (values.get(f"block.{i}.{key}") for key in ("name", "rd.bytes", "wr.bytes"))
            if name is not None and read is not None and written is not None:
                found[f"{domain.UUIDString()} {name}"] = read + written
    return found


def rate(before, now, seconds):
    """MB/s between two readings, or None without two to compare. A disk counts when both have it
    and its counter did not start over."""
    if not 0 < seconds <= MAX_WINDOW:
        return None
    moved = [now[key] - before[key] for key in now.keys() & before.keys() if now[key] >= before[key]]
    if not moved and now:
        return None
    return round(sum(moved) / seconds / 10**6, 3)


_last = {}  # the worker's previous reading of each host


def host_rate(pk, wvm, busy=()):
    """MB/s since the worker's previous reading of the host; None for its first."""
    taken, found = time.monotonic(), counters(wvm, busy)
    before, _last[pk] = _last.get(pk), (taken, found)
    return rate(before[1], found, taken - before[0]) if before else None


def live_reading(wvm, previous=None, busy=()):
    """(MB/s since previous, the reading to pass next time). It travels in a URL, so it has the sum
    and a digest of the disks: a VM that started or stopped in between gives no value."""
    found = counters(wvm, busy)
    now = {"time": time.time(), "bytes": sum(found.values()),
           "disks": hashlib.sha256("\n".join(sorted(found)).encode()).hexdigest()[:16]}
    value = None
    if previous and previous["disks"] == now["disks"]:
        value = rate({"all": previous["bytes"]}, {"all": now["bytes"]}, now["time"] - previous["time"])
    return value, now
