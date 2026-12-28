"""Bounded host sampling and change notifications from the existing worker."""
import hashlib
import logging
import os
import threading
import time
from contextlib import suppress
from datetime import timedelta

from cryptography import x509
from django.conf import settings
from django.db import close_old_connections, transaction
from django.db.models import Max
from django.db.models.functions import TruncHour
from django.utils import timezone
from libvirt import VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE, libvirtError

from appsettings.models import AppSettings
from computes import diagnostics, hardware, hostpower, lost, speed, writeback
from computes.models import Compute
from operations.alerts import alert
from operations.events import WARNING
from operations.utils import say
from power import order
from vrtManager.domstats import domain_stats
from . import disk_io, traffic, usage
from .activity import busy_vms
from .alarm_words import messages
from .models import HostAlarm, HostSample, Instance, MonitorEvent, SavedConfig

METRICS = ("cpu", "memory", "storage")
_pending = {}
_lookups = {}  # {host: the ms its last name lookup took}, until a reading has it
_late = set()  # hosts that answered, but not yet to everything asked
logger = logging.getLogger(__name__)


def thresholds():
    """The percent of each above which a host is short of it (the Settings page's Monitoring tab)."""
    saved = dict(AppSettings.objects.filter(key__in=[f"HOST_{key.upper()}_LIMIT" for key in METRICS]).values_list("key", "value"))
    limits = {}
    for key in METRICS:
        value = saved.get(f"HOST_{key.upper()}_LIMIT", "")
        limits[key] = int(value) if value.isdecimal() else int(os.getenv(f"MOLNHEIM_{key.upper()}_THRESHOLD", 85 if key == "storage" else 90))
    return limits


def event(subject, detail, warning=False, notify="", resolved=False, compute=None, level=None):
    """An entry of the monitor's history; notify: the event of operations.events the targets are told of."""
    if not resolved or not notify:  # recoveries are one entry, however many events they end
        MonitorEvent.objects.create(subject=subject, detail=detail, warning=warning)
    if notify:
        said = messages(detail)
        alert(say("%(name)s: %(message)s", name=subject, message=said), said, event=notify, level=level, resolved=resolved, compute=compute, path="/attention/")


def event_of(condition):
    """The event of a host's alarm."""
    return "host.offline" if condition == "offline" else "host.usage" if condition in METRICS else "host.slow" if condition.startswith("slow:") else "host.hardware"


def level_of(condition):
    """What is no hurry waits for the end of a target's quiet hours; None: as the event is."""
    return WARNING if condition.startswith("found:slight:") or condition == "probe" else None


def storage(proxy):
    values = []
    for pool in proxy.wvm.listAllStoragePools(VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE):
        _, size, used, _ = pool.info()
        if size:
            values.append(100 * used / size)
    return max(values, default=None)


def read(host, busy=(), found=None):
    """What the host tells of itself, or None when it cannot be reached. found: given that dict as soon as the host is
    known to answer, so that what was read by then counts when the rest takes too long."""
    if not host.status:
        return None
    proxy = host.proxy
    values = {}
    if found is not None:
        found[host.pk] = values
    try:
        ram, cores = int(proxy.host_info[1]) * 1048576, int(proxy.host_info[2])
        values.update(ram=ram, cores=cores)
    except (libvirtError, AttributeError, TypeError, ValueError, IndexError):
        logger.debug("Size unavailable for host %s", host.pk)
    try:
        values["answer_ms"] = speed.answer(proxy.wvm)
    except (libvirtError, AttributeError, TypeError):
        logger.debug("Answer time unavailable for host %s", host.pk)
    for key, getter in (("memory", lambda: proxy.get_memory_usage()["percent"]),
                        ("cpu", lambda: proxy.get_cpu_usage()["usage"]), ("storage", lambda: storage(proxy))):
        try:
            value = getter()
            if value is not None:
                values[key] = max(0, min(100, round(value)))
        except (libvirtError, KeyError, TypeError, ZeroDivisionError, ValueError):
            logger.debug("Metric %s unavailable for host %s", key, host.pk)
    try:
        values["disk_io"], values["disk_iops"], values["disk_ms"] = disk_io.host_rates(host.pk, proxy.wvm, busy)
    except (libvirtError, TypeError, ValueError):
        logger.debug("Disk I/O unavailable for host %s", host.pk)
    return values


def hardware_key(kind, *parts):
    # Stable identity even when a sensor value changes or its label is long.
    return kind + ":" + hashlib.sha256("\0".join(parts).encode()).hexdigest()


def update_alarms(host, sample, conditions, observed):
    """Missing telemetry must never resolve an incident."""
    active = {a.condition: a for a in HostAlarm.objects.filter(compute=host, resolved_at=None)}
    recovered = []
    for key, alarm in active.items():
        kind = key.partition(":")[0]
        measured = key in observed or (kind == "fault" and "faults" in observed) or (kind == "found" and "found" in observed)
        if measured and key not in conditions:
            alarm.resolved_at = sample.at
            alarm.save(update_fields=["resolved_at"])
            recovered.append((event_of(key), "Connected" if key == "offline" else f"Recovered from {alarm.detail}"))
    if recovered:
        event(host.name, " · ".join(detail for _event, detail in recovered)[:255])
    for name in dict.fromkeys(name for name, _detail in recovered):
        event(host.name, " · ".join(detail for event_name, detail in recovered if event_name == name)[:255], notify=name, resolved=True, compute=host)
    for key, detail in conditions.items():
        alarm = active.get(key)
        if alarm:
            HostAlarm.objects.filter(pk=alarm.pk).update(detail=detail[:255], observed_at=sample.at)
        else:
            HostAlarm.objects.create(compute=host, condition=key, detail=detail[:255], observed_at=sample.at)
            event(host.name, detail[:255], True, notify=event_of(key), compute=host, level=level_of(key))


@transaction.atomic
def record(host, values, sensors=None):
    before = HostSample.objects.filter(compute=host).order_by("-at", "-pk").first()
    first_sample = before is None
    online = values is not None
    values = values or {}
    limits = thresholds()
    warnings = [k for k in METRICS if k in values and values[k] >= limits[k]]
    probed = sensors is not None
    sensors = sensors or {}
    readings = sensors.get("readings", [])
    hottest = max((r["value"] for r in readings if r["unit"] == "°C" and r["value"] is not None), default=None)
    alarms = [r for r in readings if r["alarm"]]
    if alarms or sensors.get("error") or sensors.get("faults") or sensors.get("problems"):
        warnings.append("hardware")
    sample = HostSample.objects.create(compute=host, online=online, warnings=warnings, hardware=sensors, temperature=hottest, **values)
    if online:
        diagnostics.record_success(host)
        if first_sample:
            event(host.name, "Connected")
    observed = {"offline", *values, *(f"slow:{name}" for name in ("answer", "lookup") if values.get(f"{name}_ms") is not None)}
    conditions = {} if online or host.off_since else {"offline": "Host unreachable"}  # switched off from the panel, it is no fault
    if online:
        hostpower.forget_late(host, sample.at)
        conditions |= speed.found(host, values, before)
    for key in warnings:
        if key in limits:
            conditions[key] = f"{key.upper()} at {values[key]}% (threshold {limits[key]}%)"
    if probed:
        observed.add("probe")
        if sensors.get("error"):
            conditions["probe"] = sensors["error"]
        if "faults" in sensors and not sensors.get("error"):
            observed.add("faults")
        for fault in sensors.get("faults", []):
            conditions[hardware_key("fault", fault)] = fault
        if "problems" in sensors:
            observed.add("found")
        for what, text in sensors.get("problems", []):
            conditions[hardware_key("found:slight" if what.startswith(("port ", "clock")) else "found", what)] = text
        for reading in readings:
            key = hardware_key("sensor", reading["source"], reading["name"])
            observed.add(key)
            if reading["alarm"]:
                conditions[key] = (f"Hardware alert: {reading['name']} {reading['value']} "
                                   f"{reading['unit']} · {reading['status']}")
    update_alarms(host, sample, conditions, observed)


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


def sample_guests(host, working=(), started=None):
    """started: {VM's name: when its QEMU started}, as the host tells over SSH."""
    import libvirt

    flags = libvirt.VIR_DOMAIN_STATS_CPU_TOTAL | libvirt.VIR_DOMAIN_STATS_VCPU | libvirt.VIR_DOMAIN_STATS_BALLOON
    flags |= libvirt.VIR_DOMAIN_STATS_BLOCK | libvirt.VIR_DOMAIN_STATS_INTERFACE
    records = domain_stats(host.connection, flags, working, libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_NOWAIT)
    from instances.activity import inventory_activity
    from vrtManager.instance.drift import is_running
    from .drift import live_drift

    busy = inventory_activity()
    guests = {vm.uuid: vm for vm in Instance.objects.select_related(None).filter(
        compute=host, is_template=False).only("uuid", "tuning_samples", "tuning_ack", "disk_warning", "agent_issue", "compute_id",
                                                 "config_differs", "open_findings", "disk_acknowledged", "agent_acknowledged", "oldest_snapshot", "file_systems", "running_id",
                                                 "running_since")}
    # the last kept settings of each: only another one is written
    kept = dict(SavedConfig.objects.filter(instance__in=[vm.pk for vm in guests.values()]).order_by("pk").values_list("instance", "digest"))
    asked = 0  # guest agents: one that hangs takes seconds
    for domain, values in records:
        uuid = domain.UUIDString()
        vm = guests.get(uuid)
        if vm is None:
            continue
        if type(number := domain.ID()) is int:
            vm.note_running(host, number, (started or {}).get(domain.name()), timezone.now())
        try:
            # XMLDesc can wait behind a VM job despite NOWAIT on the stats call.
            differs, oldest = vm.config_differs, vm.oldest_snapshot
            if uuid not in busy:
                xml = domain.XMLDesc(0)
                vm.note_warnings(xml)
                saved = domain.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE) if is_running(xml) else xml
                if is_running(xml) and not host.read_only:
                    with suppress(libvirtError):  # its other readings do not wait for this one
                        usage.ask_for_memory(domain, xml)
                if is_running(xml) and asked < 5:
                    asked += vm.note_file_systems(domain, int(time.time()))
                differs = saved is not xml and bool(live_drift(xml, saved))
                vm.note_findings(saved)
                SavedConfig.note(vm, saved, last=kept.get(vm.pk))
                oldest = usage.oldest_snapshot(domain)
        except libvirtError:
            pass
        if (differs, oldest) != (vm.config_differs, vm.oldest_snapshot):
            Instance.objects.filter(pk=vm.pk, compute=host, uuid=uuid).update(config_differs=differs, oldest_snapshot=oldest)
        now = int(time.time())
        cpu, cores = values.get("cpu.time"), values.get("vcpu.current")
        if not cores or not cpu:
            continue
        usable, total = values.get("balloon.usable"), values.get("balloon.available")
        free = None
        if total and usable is not None and 0 <= usable <= total and 0 <= now - values.get("balloon.last-update", 0) < 600:
            free = round(100 * usable / total, 1)
        usage.note(vm, values, free)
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
    usage.retain(now)
    traffic.retain((now - timedelta(days=365)).date())
    HostAlarm.objects.filter(resolved_at__lt=now - timedelta(days=30)).delete()
    MonitorEvent.objects.filter(at__lt=now - timedelta(days=30)).delete()
    for detail in certificates(now):
        if not MonitorEvent.objects.filter(subject="Certificate", detail=detail, at__gt=now-timedelta(days=1)).exists():
            event("Certificate", detail, True, notify="panel.certificate")
    recent = HostSample.objects.filter(at__gt=now - timedelta(minutes=5)).values("compute_id")
    hosts = list(Compute.objects.exclude(pk__in=recent).order_by("pk"))
    answers, probes, busy = {}, {}, busy_vms()

    def fetch(host):
        try:
            started, values = None, read(host, busy, answers)
            answered = values is not None
            if answered:
                answers[host.pk] = values
            if answered and hardware.enabled(host):
                probe = hardware.collect(host)
                writeback.note(host, probe.pop("writeback", None))
                started = probe.pop("started", None)
                traffic.note(host, probe.get("ports", ()), time.time())
                probes[host.pk] = probe
            if answered:
                sample_guests(host, busy, started)
                usage.note_pools(host)
                lost.note(host)
                order.note(host)
                with suppress(libvirtError):  # last: a host whose DNS is broken takes many seconds, maybe until after this pass
                    _lookups[host.pk] = speed.lookup(host.proxy.wvm)
        except Exception as error:
            logger.warning("Host %s monitoring failed (%s)", host.pk, type(error).__name__)
        finally:
            close_old_connections()

    deadline = time.monotonic() + (38 if any(hardware.enabled(h) for h in hosts) else 10)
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
            _late.discard(host.pk)
            thread.start()
            started.append(thread)
    for thread in started:
        thread.join(max(0, deadline - time.monotonic()))
    current = set(Compute.objects.filter(pk__in=_pending).values_list("pk", flat=True))
    for host in hosts:
        if host.pk in current:
            # copied: its thread may still add to it
            values = dict(answers[host.pk]) if host.pk in answers else None
            if values is not None and host.pk in _lookups:
                values["lookup_ms"] = _lookups.pop(host.pk)
            if values is not None and _pending[host.pk].is_alive():
                _late.add(host.pk)
            elif values is None and host.pk in _late:
                continue  # it answered, and one of its VMs still does not: no reading is not an outage
            sensors = probes.get(host.pk)
            if values is not None and hardware.enabled(host) and sensors is None:
                sensors = {"error": "Hardware sampling deadline exceeded"}
            record(host, values, sensors)
