"""What a host's virtual machines read and write together, from libvirt's counters."""
import hashlib
import time

import libvirt

from vrtManager.domstats import domain_stats

MAX_WINDOW = 15 * 60  # seconds: an older reading is no start for an average
BYTES, REQUESTS = ("rd.bytes", "wr.bytes"), ("rd.reqs", "wr.reqs")
TIMES = ("rd.times", "wr.times")  # ns they took


def _records(wvm, busy):
    """libvirt's block counters of the running VMs.
    One busy with a job, of the panel's (busy: their UUIDs) or another, is left out: its answer could take as long as the job."""
    return domain_stats(
        wvm, libvirt.VIR_DOMAIN_STATS_BLOCK, busy,
        libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_RUNNING | libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_NOWAIT)


def _sums(records, keys):
    """{VM and disk: both counters together, since the VM started}"""
    found = {}
    for domain, values in records:
        for i in range(values.get("block.count", 0)):
            name, read, written = (values.get(f"block.{i}.{key}") for key in ("name", *keys))
            if name is not None and read is not None and written is not None:
                found[f"{domain.UUIDString()} {name}"] = read + written
    return found


def counters(wvm, busy=()):
    """{VM and disk: bytes read and written since the VM started}"""
    return _sums(_records(wvm, busy), BYTES)


def rate(before, now, seconds, unit=10**6):
    """MB/s, or how many a second with unit 1, between two readings, or None without two to compare. A disk counts when both have it
    and its counter did not start over."""
    if not 0 < seconds <= MAX_WINDOW:
        return None
    moved = [now[key] - before[key] for key in now.keys() & before.keys() if now[key] >= before[key]]
    if not moved and now:
        return None
    return round(sum(moved) / seconds / unit, 3)


def wait(before, now):
    """The milliseconds a request took on average between two readings, each ({VM and disk: requests}, {.. : ns}); None
    without a request."""
    asked = took = 0
    for key in now[0].keys() & before[0].keys() & now[1].keys() & before[1].keys():
        requests, time_ = now[0][key] - before[0][key], now[1][key] - before[1][key]
        if requests > 0 and time_ >= 0:
            asked, took = asked + requests, took + time_
    return round(took / asked / 10**6, 2) if asked else None


_last = {}  # the worker's previous reading of each host


def host_rates(pk, wvm, busy=()):
    """(MB/s, requests a second, ms a request took) since the worker's previous reading of the host; None for its first."""
    taken, records = time.monotonic(), _records(wvm, busy)
    moved, asked, took = (_sums(records, keys) for keys in (BYTES, REQUESTS, TIMES))
    before, _last[pk] = _last.get(pk), (taken, moved, asked, took)
    if not before:
        return None, None, None
    seconds = taken - before[0]
    return rate(before[1], moved, seconds), rate(before[2], asked, seconds, 1), (
        wait(before[2:], (asked, took)) if 0 < seconds <= MAX_WINDOW else None)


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
