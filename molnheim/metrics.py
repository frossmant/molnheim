"""GET /metrics: the hosts, VMs, storage pools, backups and alarms for Prometheus, from what the worker has
kept. It asks no host. A scrape sends an API token (Authorization: Bearer) of a user with See host health; the
VMs are those the user sees."""
from datetime import timedelta

from django.db.models import Count, Max, OuterRef, Q, Subquery
from django.http import HttpResponse
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework.authentication import get_authorization_header
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import BasePermission

from accounts.auth import TokenAuthentication
from accounts.rights import visible_vms
from computes.models import Compute
from instances.models import HostAlarm, HostSample, PoolSample, ServiceCheck, VMSample
from operations.models import Operation, last_seen
from vmbackups.models import Backup


class MetricsAuthentication(TokenAuthentication):
    """The API's tokens, also as "Bearer", which is what Prometheus sends."""

    def _bearer(self, request):
        header = get_authorization_header(request).split()
        if len(header) == 2 and header[0].lower() == b"bearer":
            return self.authenticate_credentials(header[1])
        return None


class SeesHosts(BasePermission):
    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated and request.user.has_perm("accounts.monitor_hosts"))


def escaped(value):
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class Page:
    def __init__(self):
        self.families = {}

    def add(self, name, text, value, **labels):
        """One value; None is left out, as Prometheus has no value for unknown."""
        if value is None:
            return
        rows = self.families.setdefault(name, (text, []))[1]
        marks = ",".join(f'{key}="{escaped(label)}"' for key, label in labels.items())
        rows.append(f"molnheim_{name}{{{marks}}} {float(value):.15g}" if marks else f"molnheim_{name} {float(value):.15g}")

    def text(self):
        return "".join(f"# HELP molnheim_{name} {text}\n# TYPE molnheim_{name} gauge\n" + "\n".join(rows) + "\n"
                       for name, (text, rows) in self.families.items())


def collect(user):
    now, page = timezone.now(), Page()
    recent = now - timedelta(minutes=20)
    newest = HostSample.objects.filter(compute=OuterRef("pk"), at__gte=recent).order_by("-at", "-pk")
    samples = HostSample.objects.in_bulk(filter(None, Compute.objects.annotate(s=Subquery(newest.values("pk")[:1])).values_list("s", flat=True)))
    by_host = {sample.compute_id: sample for sample in samples.values()}
    hosts = {host.pk: host for host in Compute.objects.order_by("name")}
    for host in hosts.values():
        labels = {"host": host.name, "cluster": host.cluster}
        page.add("host_maintenance", "1 while the host is in maintenance", bool(host.maintenance_since), **labels)
        if sample := by_host.get(host.pk):
            page.add("host_up", "1 if the last reading reached the host", sample.online, **labels)
            page.add("host_cpu_percent", "CPU use", sample.cpu, **labels)
            page.add("host_memory_percent", "Memory use", sample.memory, **labels)
            page.add("host_disk_io_megabytes_per_second", "What its VMs read and write", sample.disk_io, **labels)
            page.add("host_disk_iops", "Requests a second in which its VMs read and write", sample.disk_iops, **labels)
            page.add("host_disk_response_milliseconds", "How long its storage takes for a request of its VMs", sample.disk_ms, **labels)
            page.add("host_temperature_celsius", "Highest temperature", sample.temperature, **labels)
    today = timezone.localdate()
    seen = set()
    for pool in PoolSample.objects.filter(day__gte=today - timedelta(days=1)).order_by("-day"):
        if (pool.compute_id, pool.name) not in seen:
            seen.add((pool.compute_id, pool.name))
            labels = {"host": hosts[pool.compute_id].name if pool.compute_id in hosts else "", "pool": pool.name}
            page.add("pool_capacity_bytes", "Size of the storage pool", pool.capacity, **labels)
            page.add("pool_used_bytes", "Space used in the storage pool", pool.used, **labels)
    for row in (HostAlarm.objects.filter(resolved_at__isnull=True).order_by("compute__name")
                .values("compute__name", new=Q(acknowledged_at__isnull=True)).annotate(n=Count("pk"))):
        page.add("host_alarms", "Open alarms", row["n"], host=row["compute__name"],
                 acknowledged="false" if row["new"] else "true")

    # its own order would make a group of each row
    vms = list(visible_vms(user).filter(is_template=False).select_related("compute").order_by("name", "pk"))
    keys = [vm.pk for vm in vms]
    latest = {}
    for sample in VMSample.objects.filter(instance__in=keys, at__gte=recent).order_by("at"):
        latest[sample.instance_id] = sample
    backups = dict(Backup.objects.filter(instance__in=keys, state=Backup.READY, damage=[]).order_by()
                   .values_list("instance").annotate(Max("created_at")))
    for vm in vms:
        labels = {"vm": vm.name, "uuid": vm.uuid, "host": vm.compute.name}
        if sample := latest.get(vm.pk):
            page.add("vm_cpu_percent", "Use of its vCPUs", sample.cpu, **labels)
            page.add("vm_memory_percent", "Use of its memory, as the guest reports it", sample.memory, **labels)
            page.add("vm_disk_io_megabytes_per_second", "What it reads and writes", sample.disk_io, **labels)
            page.add("vm_disk_response_milliseconds", "How long its storage takes for a request", sample.disk_ms, **labels)
            page.add("vm_network_megabits_per_second", "What it sends and receives", sample.network, **labels)
            page.add("vm_disk_bytes", "What its disks take on their storage", sample.disk_bytes, **labels)
        page.add("vm_running", "1 if it was running at the last reading", vm.pk in latest, **labels)
        page.add("vm_snapshot_oldest_timestamp_seconds", "When its oldest snapshot was taken",
                 vm.oldest_snapshot and vm.oldest_snapshot.timestamp(), **labels)
        page.add("vm_backup_last_timestamp_seconds", "When its newest backup was made",
                 vm.pk in backups and backups[vm.pk].timestamp() or None, **labels)
    for check in ServiceCheck.objects.filter(enabled=True, instance__in=keys).select_related("instance"):
        labels = {"service": check.name, "vm": check.instance.name, "uuid": check.instance.uuid}
        if check.state in (check.OK, check.SOON, check.DOWN):  # not while the VM is off, or before the first try
            page.add("service_up", "1 if the service answered when it was last tried", check.state != check.DOWN, **labels)
            page.add("service_response_milliseconds", "How long the service took to answer", check.took if check.state != check.DOWN else None, **labels)
        page.add("service_certificate_ends_timestamp_seconds", "When the certificate of the service ends", check.ends and check.ends.timestamp(), **labels)
    page.add("vms", "Virtual machines", len(vms))
    for state in (Operation.QUEUED, Operation.RUNNING):
        page.add("jobs", "Jobs now", Operation.objects.filter(state=state).count(), state=state)
    page.add("jobs_failed_24h", "Jobs that failed in the last day",
             Operation.objects.filter(state=Operation.FAILED, finished_at__gte=now - timedelta(days=1)).count())
    seen_at = last_seen()
    page.add("worker_last_seen_timestamp_seconds", "When the worker last reported", seen_at and seen_at.timestamp())
    return page.text()


@extend_schema(exclude=True)
@api_view(["GET"])
@authentication_classes([MetricsAuthentication])
@permission_classes([SeesHosts])
def metrics(request):
    answer = HttpResponse(collect(request.user), content_type="text/plain; version=0.0.4; charset=utf-8")
    answer["Cache-Control"] = "no-store"
    return answer
