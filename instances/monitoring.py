"""Bounded host sampling and change notifications from the existing worker."""
import logging
import os
import threading
import time
from datetime import timedelta

from cryptography import x509
from django.conf import settings
from django.db import close_old_connections, transaction
from django.db.models import Max
from django.db.models.functions import TruncHour
from django.utils import timezone
from libvirt import VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE, libvirtError

from computes import diagnostics, hardware
from computes.models import Compute
from operations.alerts import alert
from operations.utils import say
from .models import HostSample, Instance, MonitorEvent

METRICS = ("cpu", "memory", "storage")
_pending = {}
logger = logging.getLogger(__name__)


def thresholds():
    return {key: int(os.getenv(f"MOLNHEIM_{key.upper()}_THRESHOLD", 85 if key == "storage" else 90)) for key in METRICS}


def event(subject, detail, warning=False, notify=True):
    MonitorEvent.objects.create(subject=subject, detail=detail, warning=warning)
    if notify:
        alert(say("%(name)s", name=subject), say("%(message)s", message=detail))


def storage(proxy):
    values = []
    for pool in proxy.wvm.listAllStoragePools(VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE):
        _, size, used, _ = pool.info()
        if size:
            values.append(100 * used / size)
    return max(values, default=None)


def read(host):
    if not host.status:
        return None
    proxy = host.proxy
    values = {}
    for key, getter in (("memory", lambda: proxy.get_memory_usage()["percent"]),
                        ("storage", lambda: storage(proxy)), ("cpu", lambda: proxy.get_cpu_usage()["usage"])):
        try:
            value = getter()
            if value is not None:
                values[key] = max(0, min(100, round(value)))
        except (libvirtError, KeyError, TypeError, ZeroDivisionError, ValueError):
            logger.debug("Metric %s unavailable for host %s", key, host.pk)
    return values


def record(host, values, sensors=None):
    old = HostSample.objects.filter(compute=host).order_by("-at").first()
    online = values is not None
    values = values or {}
    limits = thresholds()
    warnings = [k for k, v in values.items() if v >= limits[k]]
    sensors = sensors or {}
    readings = sensors.get("readings", [])
    hottest = max((r["value"] for r in readings if r["unit"] == "°C"), default=None)
    alarms = [r for r in readings if r["alarm"]]
    if alarms or sensors.get("error") or sensors.get("faults"):
        warnings.append("hardware")
    HostSample.objects.create(compute=host, online=online, warnings=warnings, hardware=sensors, temperature=hottest, **values)
    if online:
        diagnostics.record_success(host)
    if not old or old.online != online:
        event(host.name, "Connected" if online else "Host unreachable", not online, bool(old) or not online)
    previous = old.hardware if old else {}
    prior = {(r["source"], r["name"]) for r in previous.get("readings", []) if r["alarm"]}
    new = [r for r in alarms if (r["source"], r["name"]) not in prior]
    if new:
        first = new[0]
        event(host.name, f"Hardware alert ({len(new)}): {first['name']} {first['value']} {first['unit']} · {first['status']}", True)
    for fault in sensors.get("faults", []):
        if fault not in previous.get("faults", []):
            event(host.name, fault, True)
    if sensors.get("error") and not previous.get("error"):
        event(host.name, sensors["error"], True)
    for key in warnings:
        if key in limits and (not old or key not in old.warnings):
            event(host.name, f"{key.upper()} at {values[key]}% (threshold {limits[key]}%)", True)


def certificates(now):
    days = int(os.getenv("MOLNHEIM_CERT_WARNING_DAYS", 30))
    warnings = []
    for folder in ("tls", "ca", "pki"):
        for path in (settings.BASE_DIR / "config" / folder).rglob("*"):
            if path.is_symlink() or path.suffix.lower() not in (".crt", ".pem") or not path.is_file():
                continue
            try:
                raw = path.read_bytes()
                if b"BEGIN CERTIFICATE" not in raw and path.suffix == ".pem":
                    continue
                expiry = min(cert.not_valid_after_utc for cert in x509.load_pem_x509_certificates(raw))
                if expiry > now + timedelta(days=days):
                    continue
                detail = f"{path.name} expires {expiry.date()}" if expiry > now else f"{path.name} expired {expiry.date()}"
            except (OSError, ValueError):
                detail = f"{path.name} cannot be read"
            warnings.append(detail[:255])
    return warnings


def sample_guests(host):
    import libvirt

    flags = libvirt.VIR_DOMAIN_STATS_CPU_TOTAL | libvirt.VIR_DOMAIN_STATS_VCPU | libvirt.VIR_DOMAIN_STATS_BALLOON
    records = host.connection.getAllDomainStats(flags, libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_NOWAIT)
    counters = {dom.UUIDString(): values for dom, values in records}
    now = int(time.time())
    for vm in Instance.objects.filter(compute=host, is_template=False).only("uuid", "tuning_samples"):
        values = counters.get(vm.uuid, {})
        cpu, cores = values.get("cpu.time"), values.get("vcpu.current")
        if not cores or not cpu:
            continue
        usable, total = values.get("balloon.usable"), values.get("balloon.available")
        free = None
        if total and usable is not None and 0 <= usable <= total and 0 <= now - values.get("balloon.last-update", 0) < 600:
            free = round(100 * usable / total, 1)
        history = vm.tuning_samples[-3:] + [[now, cpu, cores, free]]
        Instance.objects.filter(pk=vm.pk, compute=host, uuid=vm.uuid).update(tuning_samples=history)


@transaction.atomic
def retain_history(now):
    """Keep one reading per host per completed hour after the first week."""
    HostSample.objects.filter(at__lt=now - timedelta(days=365)).delete()
    cutoff = (now - timedelta(days=7)).replace(minute=0, second=0, microsecond=0)
    old = HostSample.objects.filter(archived=False, at__lt=cutoff)
    keep = old.values("compute_id", hour=TruncHour("at")).annotate(last=Max("pk")).values("last")
    old.filter(pk__in=keep).update(archived=True, hardware={}, warnings=[])
    old.delete()


def sample():
    now = timezone.now()
    retain_history(now)
    MonitorEvent.objects.filter(at__lt=now - timedelta(days=30)).delete()
    for detail in certificates(now):
        if not MonitorEvent.objects.filter(subject="Certificate", detail=detail, at__gt=now-timedelta(days=1)).exists():
            event("Certificate", detail, True)
    recent = HostSample.objects.filter(at__gt=now - timedelta(minutes=5)).values("compute_id")
    hosts = list(Compute.objects.exclude(pk__in=recent).order_by("pk"))
    answers, probes = {}, {}

    def fetch(host):
        try:
            answers[host.pk] = read(host)
            if answers[host.pk] is not None and hardware.enabled(host):
                probes[host.pk] = hardware.collect(host)
            if answers[host.pk] is not None:
                sample_guests(host)
        except Exception as error:
            logger.warning("Host %s monitoring failed (%s)", host.pk, type(error).__name__)
        finally:
            close_old_connections()

    deadline = time.monotonic() + (28 if any(hardware.enabled(h) for h in hosts) else 10)
    for pk, thread in list(_pending.items()):
        if not thread.is_alive():
            del _pending[pk]
    started = []
    for host in hosts:
        if host.pk not in _pending:
            if sum(t.is_alive() for t in _pending.values()) >= 32:
                continue
            thread = threading.Thread(target=fetch, args=(host,), daemon=True)
            _pending[host.pk] = thread
            thread.start()
            started.append(thread)
    for thread in started:
        thread.join(max(0, deadline - time.monotonic()))
    current = set(Compute.objects.filter(pk__in=_pending).values_list("pk", flat=True))
    for host in hosts:
        if host.pk in current:
            values = answers.get(host.pk)
            sensors = probes.get(host.pk)
            if values is not None and hardware.enabled(host) and sensors is None:
                sensors = {"error": "Hardware sampling deadline exceeded"}
            record(host, values, sensors)
