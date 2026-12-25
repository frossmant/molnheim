"""What the physical network ports of a host move, from their counters as the hardware monitoring reads them (computes.health.ports), kept per day."""
from django.db import transaction
from django.utils import timezone

from .models import HostTraffic

_last = {}  # the worker's previous counters: {(host, port): (when, bytes)}
LONGEST = 1800  # seconds between two readings that still tell a rate


def note(host, ports, now):
    """ports: the rows of a reading, each with bytes (received and sent since the host started) and speed (Mbit/s, or None)."""
    day = timezone.localdate()
    for row in ports:
        if row.get("bytes") is None or not row["used"]:
            continue
        key = (host.pk, row["name"])
        before, _last[key] = _last.get(key), (now, row["bytes"])
        if before is None or not 0 < now - before[0] <= LONGEST or row["bytes"] < before[1]:
            continue  # the first one, or the host was restarted
        rate = (row["bytes"] - before[1]) * 8 / (now - before[0]) / 1e6
        with transaction.atomic():
            kept, made = HostTraffic.objects.select_for_update().get_or_create(
                compute=host, port=row["name"], day=day, defaults={"mean": rate, "peak": rate, "readings": 1, "speed": row.get("speed")})
            if not made:
                kept.mean = (kept.mean * kept.readings + rate) / (kept.readings + 1)
                kept.peak, kept.readings, kept.speed = max(kept.peak, rate), kept.readings + 1, row.get("speed") or kept.speed
                kept.save(update_fields=["mean", "peak", "readings", "speed"])


def retain(day):
    HostTraffic.objects.filter(day__lt=day).delete()
