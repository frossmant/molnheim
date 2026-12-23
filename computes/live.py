"""Short Linux usage samples for the administrator's live host view."""
import math
import threading
from collections import defaultdict
from datetime import timedelta

from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from . import hardware
from .models import Compute

# One SSH connection and two readings. Only send the executable name, never its arguments.
SCRIPT = r"""export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
counters() {
    awk '{print "clock", $1}' /proc/uptime
    awk '/^cpu[0-9]* / {printf "cpu %s %.0f %.0f\n",$1,$2+$3+$4+$5+$6+$7+$8+$9,$5+$6}' /proc/stat
    awk 'NR>2 {sub(/:/," "); if ($1!="lo") print "net",$1,$2,$10}' /proc/net/dev
    awk '$3 !~ /^(loop|ram|fd)/ {print "io",$3,$6,$10,$13}' /proc/diskstats
}
counters
sleep 1
counters
awk '{print "load", $1, $2, $3, $4}' /proc/loadavg
awk '/^(MemTotal|MemFree|MemAvailable|Cached|Buffers|SwapTotal|SwapFree):/ {print "mem",$1,$2}' /proc/meminfo
awk '/^cpu MHz/ {sum+=$4;n++} END {if(n)print "mhz", int(sum/n)}' /proc/cpuinfo
timeout 2 df -lPk -x tmpfs -x devtmpfs 2>/dev/null | awk 'NR>1 && $2>0 {print "fs",$2,$3,$5,$6}' | head -64
ps -eo pid=,nlwp=,rss=,pcpu=,comm= --sort=-pcpu 2>/dev/null | head -32 | sed 's/^/proc /'
ps -eo pid=,nlwp=,rss=,pcpu=,comm= --sort=-rss 2>/dev/null | head -32 | sed 's/^/proc /'
""" + hardware.TUNED
_slots = threading.BoundedSemaphore(4)


def parse(text):
    counters = defaultdict(dict)
    clocks, files, memory, processes = [], [], {}, {}
    data = {"tuned": hardware.active_profile(text), "cores": [], "net": [], "io": [], "files": files, "memory": memory}
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        kind, name = fields[:2]
        try:
            if kind == "clock":
                clocks.append(float(name))
            elif kind in ("cpu", "net", "io"):
                values = tuple(int(v) for v in fields[2:])
                if len(values) == (3 if kind == "io" else 2) and len(clocks) in (1, 2):
                    counters[kind, name][len(clocks)] = values
            elif kind == "load" and len(fields) == 5:
                data["load"] = " / ".join(fields[1:4])
                data["tasks"] = fields[4]
            elif kind == "mhz":
                data["mhz"] = int(name)
            elif kind == "mem":
                memory[name.rstrip(":")] = int(fields[2]) * 1024
            elif kind == "fs":
                files.append((fields[4], int(name)*1024, int(fields[2])*1024, int(fields[3].rstrip("%"))))
            elif kind == "proc" and len(fields) >= 6:
                cpu = float(fields[4])
                if math.isfinite(cpu):
                    processes[int(name)] = (int(name), " ".join(fields[5:])[:48], int(fields[2]), int(fields[3])*1024, cpu)
        except (ValueError, IndexError, OverflowError):
            continue
    if len(clocks) != 2 or not (0 < clocks[0] < clocks[1] < 1e9):
        raise ValueError("Missing or invalid clock")
    elapsed = clocks[1] - clocks[0]
    data["uptime"] = timedelta(seconds=int(clocks[1]))
    for (kind, name), samples in counters.items():
        if len(samples) != 2:
            continue
        delta = [b-a for a, b in zip(samples[1], samples[2])]
        if min(delta) < 0:
            continue
        if kind == "cpu" and delta[0] and delta[0] >= delta[1]:
            busy = round((1 - delta[1]/delta[0])*100)
            if name == "cpu":
                data["cpu"] = busy
            else:
                data["cores"].append((name, busy))
        elif kind == "net":
            data["net"].append((name, round(delta[0]/elapsed), round(delta[1]/elapsed), *samples[2]))
        elif kind == "io":
            data["io"].append((name, round(delta[0]*512/elapsed), round(delta[1]*512/elapsed),
                               min(100, round(delta[2]/elapsed/10))))
    if "cpu" not in data:
        raise ValueError("Missing CPU counters")
    if memory.get("MemTotal") and "MemAvailable" in memory:
        memory["used"] = memory["MemTotal"] - memory["MemAvailable"]
        memory["percent"] = round(memory["used"] * 100 / memory["MemTotal"])
    memory["swap"] = memory.get("SwapTotal", 0) - memory.get("SwapFree", 0)
    data["net"].sort(key=lambda row: row[1]+row[2], reverse=True)
    data["io"].sort(key=lambda row: row[1]+row[2], reverse=True)
    data["processes"] = sorted(processes.values(), key=lambda row: row[4], reverse=True)
    return data


@never_cache
@require_GET
def live(request, compute_id):
    host = get_object_or_404(Compute, pk=compute_id)
    if not hardware.enabled(host):
        raise Http404
    if request.GET.get("sample") != "1":
        return render(request, "computes/live.html", {"host": host})
    return render(request, "computes/live_sample.html", read_sample(host))


def read_sample(host):
    if not _slots.acquire(blocking=False):
        return {"error": _("Sampling busy. Retrying shortly.")}
    try:
        text, error = hardware.probe(host, SCRIPT, timeout=9)
        try:
            data = {"error": error} if error else parse(text)
        except (ValueError, OverflowError):
            data = {"error": _("Linux counters unavailable. Check /proc and host permissions.")}
        return data
    finally:
        _slots.release()
