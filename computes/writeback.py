"""How much written data a host keeps in memory before its writers wait (vm.dirty_bytes, vm.dirty_ratio). On NFS,
asking for a file's size waits until all of it is sent: with many GiB, a backup holds up libvirt for minutes."""
import re

from .hardware import enabled
from .models import Compute

GIB = 1 << 30
MOST = GIB  # more than this may wait: the host is told of
ADVISED = {"vm.dirty_background_bytes": 64 << 20, "vm.dirty_bytes": 256 << 20}
FILE = "/etc/sysctl.d/90-kvm-writeback.conf"
READ = r"""
echo @summary
echo dirty $(cat /proc/sys/vm/dirty_bytes /proc/sys/vm/dirty_ratio) $(awk '/^MemTotal:/ {print $2}' /proc/meminfo) $(awk '$3 ~ /^nfs4?$/' /proc/mounts | wc -l)
"""


def parse(text):
    """{bytes, percent, memory, nfs} of READ's line; None without a whole one."""
    match = re.search(r"^dirty (\d{1,18}) (\d{1,3}) (\d{1,15}) (\d{1,6})[ \t]*$", text, re.M)
    if not match:
        return None
    limit, percent, memory, mounts = map(int, match.groups())
    return {"bytes": limit, "percent": percent, "memory": memory * 1024, "nfs": bool(mounts)}


def note(host, reading):
    if reading and reading != host.writeback:
        Compute.objects.filter(pk=host.pk).update(writeback=reading)


def most(reading):
    """The bytes that may wait: the limit in bytes counts alone when there is one."""
    return reading["bytes"] or reading["memory"] * reading["percent"] // 100


def sign(reading):
    """What an acknowledgement holds for: other settings are another finding."""
    return f"{reading['bytes']}/{reading['percent']}"


def unlimited():
    """The hosts with NFS storage that may keep more than MOST; backs_up: whether a backup target has a pool there."""
    from vmbackups.models import BackupTargetPool

    targets = set(BackupTargetPool.objects.values_list("compute", flat=True))
    rows = []
    for host in Compute.objects.exclude(writeback=None).order_by("name"):
        reading = host.writeback
        if enabled(host) and reading["nfs"] and most(reading) > MOST and sign(reading) != host.writeback_accepted:
            rows.append({"host": host, "most": most(reading), "percent": None if reading["bytes"] else reading["percent"],
                         "backs_up": host.pk in targets})
    return rows


def commands():
    lines = "".join(f"{name} = {value}\\n" for name, value in ADVISED.items())
    return f"printf '{lines}' > {FILE}\nsysctl --system"
