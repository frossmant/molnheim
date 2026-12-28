# Modified for Molnheim.
import json
import logging
import shutil
import threading
import time
from collections import Counter
from datetime import timedelta
from contextlib import suppress
from copy import copy

from admin.decorators import superuser_only
from urllib.parse import urlencode
from computes import inventory as fleet_tree
from computes import focus, lost, pool, redundancy, sensors, spare
from computes.cluster import groups as cluster_groups
from django.conf import settings
from computes.models import Cluster
from django.contrib import messages
from django.core import signing
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST
from molnheim.middleware import error_text, panel_form
from instances.disk_io import live_reading
from instances.models import HostAlarm, HostSample, Instance, LostStart
from instances.monitoring import thresholds
from instances.utils import read_list_rows, vm_states
from instances.views import vm_list_context
from libvirt import libvirtError
from logs.audit import audit, changed_fields, snapshot
from operations import claims, jobs
from operations.models import Operation
from operations.utils import busy_message, say
from vmbackups.models import Backup, BackupRun
from vmbackups.schedule import IN_MAINTENANCE
from vrtManager.connection import CONN_SOCKET, CONN_SSH
from vrtManager.hostdetails import wvmHostDetails
from vrtManager.storage import wvmStorages

from computes.forms import HostForm
from computes.models import ENDPOINT, Compute, Tag

from . import availability, diagnostics, hardware, hostkeys, speed, tools, utils

logger = logging.getLogger(__name__)

# The host CPU graph sends back the CPU sample of its previous answer; usage
# is taken since then when it is this recent, otherwise over one second.
CPU_SAMPLE_MAX_AGE = 15
CPU_SAMPLE_SIGNER = signing.TimestampSigner(salt="computes.cpu-sample")
IO_SAMPLE_SIGNER = signing.TimestampSigner(salt="computes.io_sample")


def shown_capacity(compute):
    """The compute's capacity, with what its bars show; None when it cannot
    be read."""
    given = compute.capacity
    if given:
        # the memory bar: running and shut-off VMs' memory, on a scale that
        # holds the host's memory or all given, whichever is larger
        assigned, memory = given["assigned"], given["memory"]
        assigned["stopped"] = assigned["all"] - assigned["running"]
        scale = max(assigned["all"], memory) or 1
        given["bar"] = {"running": assigned["running"] * 100 / scale, "stopped": assigned["stopped"] * 100 / scale,
                        "over": assigned["all"] > memory}
        given["memory_percent"] = round(assigned["all"] * 100 / memory) if memory else 0
        # the vCPU bar likewise: running and shut-off VMs' vCPUs against the CPUs
        vcpus, cpus = given["vcpus"], given["cpus"]
        vcpus["stopped"] = vcpus["all"] - vcpus["running"]
        cpu_scale = max(vcpus["all"], cpus) or 1
        given["cpu_bar"] = {"running": vcpus["running"] * 100 / cpu_scale, "stopped": vcpus["stopped"] * 100 / cpu_scale}
        given["vm_count"] = sum(given["vms"].values())
        # the VMs that keep a host in maintenance from being ready: all but the shut-off ones
        given["active"] = given["vm_count"] - given["vms"]["shutoff"]
    return given


def host_pools(compute):
    """The compute's active storage pools, measured now: the one its VMs' disks fill
    most to show, not one for ISO images or backups when there is another, the others (a host may have dozens) to open on a
    click; or None when they cannot be read. As last measured while a job works
    on a VM of the host: a backup's files are not waited for."""
    try:
        storages = wvmStorages(compute.hostname, compute.login, compute.type)
        pools = [pool for pool in storages.get_storages_info(measure=not compute.works_on_disks) if pool["status"]]
    except libvirtError:
        return None
    from instances.own_vm import kept_pools
    from storages.models import managed_pool

    kept = kept_pools(compute)
    pools.sort(key=lambda pool: (pool["name"] in kept or managed_pool(compute, pool["name"]), -((pool.get("size") or 0) - (pool.get("free") or 0)), pool["name"] != "default", pool["name"]))
    return {"pool": pools[0] if pools else None, "more_pools": pools[1:]}


# how the panel reaches a compute, by Compute.type
CONNECTIONS = {CONN_SSH: "SSH", CONN_SOCKET: "Socket"}


# the Computes page reads its hosts side by side, and waits this long for them in all
LIST_WAIT = 10


# what the box above the hosts tells of: a pool this full (percent), a snapshot this old
SNAPSHOT_OLD = timedelta(days=30)


def _read_host(compute):
    """Whether the panel reaches the compute, why not, its capacity
    (shown_capacity) and, for one whose host UUID is not kept yet, that UUID
    ("" when it cannot be read): every libvirt read of the list, bounded."""
    uuid = ""
    if compute.status is True and not compute.host_uuid:
        with suppress(libvirtError):
            uuid = compute.proxy.host_uuid()
    return compute.status, compute.connection_error, shown_capacity(compute), uuid


def _read_attention(compute):
    """The compute's full pools and old snapshots (get_attention); None when
    they cannot be read."""
    if compute.status is True:
        with suppress(libvirtError):
            return compute.proxy.get_attention(thresholds()["storage"], timezone.now() - SNAPSHOT_OLD)
    return None


def _read_needs(compute):
    """What the compute's VMs need of another host and what it has (migration_needs); None when
    they cannot be read. Read apart from _read_attention: a slow or failed read hides no pool."""
    if compute.status is True:
        with suppress(libvirtError):
            return compute.proxy.migration_needs(compute.busy_vms)
    return None


class _HostRead(threading.Thread):
    """One read of a host (read: _read_host, _read_attention or _read_needs) on a daemon
    thread: one stuck on its host does not hold the process when it exits."""

    def __init__(self, compute, read, stand_in=(None, 0)):
        super().__init__(daemon=True, name=f"molnheim-host-{compute.pk}")
        self.compute, self.read, self.result, self.ended = compute, read, None, None
        self.stand_in = stand_in  # a "needs" read's: (the result, when it ended) of the one before, if it read

    def run(self):
        self.result = self.read(self.compute)
        self.ended = time.monotonic()


# the reads of the Computes pages of this process, one of a host at a time: a host that
# hangs holds one thread however often the page is loaded, and no other host's
_reading = {}  # (its kind, compute pk, its connection settings): its last read
_reading_lock = threading.Lock()

# the box's reads (_read_attention, _read_needs) are waited for this long at most: one slow does not hold the page
ATTENTION_WAIT = 2
# what a host's VMs need is read again on each load; the last read that ended stands in for this
# long (seconds) when the new one outlasts ATTENTION_WAIT, so a host of many VMs is still compared
NEEDS_KEPT = 300
NEEDS_GRACE = 0.5  # how long a new read is waited for when one stands in for it (seconds)

READ_KINDS = ("host", "attention", "needs")  # _read_host, _read_attention, _read_needs


def _read_key(compute):
    """A compute as read: a compute whose connection settings change is read anew, not
    given what its old host answered."""
    return (compute.pk, *(getattr(compute, field) for field in ENDPOINT))


def _start(compute, kind):
    """compute's read of kind (READ_KINDS): one of an earlier load still running, else a new one.
    Callers hold _reading_lock."""
    key = (kind, *_read_key(compute))
    read = _reading.get(key)
    if read is None or not read.is_alive():
        # a "needs" read that ended stands in for the new one; one that failed leaves none
        stand_in = (read.result, read.ended) if kind == "needs" and read is not None and read.result is not None \
            else (None, 0)
        _reading[key] = _HostRead(copy(compute), {"host": _read_host, "attention": _read_attention,
                                                  "needs": _read_needs}[kind], stand_in)
        _reading[key].start()
    return _reading[key]


def _stand_in(read):
    """What the read of what VMs need before read said, if it ended within NEEDS_KEPT, else None."""
    result, ended = read.stand_in
    return result if time.monotonic() - ended < NEEDS_KEPT else None


def read_hosts(computes, attention=False):
    """Reads each of computes (_read_host) on its own thread: a slow host
    holds back only itself, and one not read within LIST_WAIT is shown as
    not answering. A host whose read of an earlier load still runs is not
    read again: that read is waited for. Each thread reads a copy: one still
    running later does not change what the page shows. With attention, each
    one's full pools and old snapshots too (_read_attention, compute.attention),
    waited for up to ATTENTION_WAIT: None for one that comes later."""
    if computes:
        busy = computes[0].busy_vms  # read here, not in each thread
        for compute in computes:
            compute.busy_vms = busy
    with _reading_lock:
        keys = {(kind, *_read_key(compute)) for compute in computes for kind in READ_KINDS}
        # reads ended of computes deleted or changed since: their copies (and credentials) go
        for key in [key for key, read in _reading.items() if key not in keys and not read.is_alive()]:
            del _reading[key]
        reads = {compute: _start(compute, "host") for compute in computes}
        scans = {compute: _start(compute, "attention") for compute in computes} if attention else {}
        needs = {compute: _start(compute, "needs") for compute in computes} if attention else {}
        stand_ins = {compute: _stand_in(read) for compute, read in needs.items()}
    started = time.monotonic()
    for read in reads.values():
        read.join(max(0, started + LIST_WAIT - time.monotonic()))
    for scan in scans.values():
        scan.join(max(0, started + ATTENTION_WAIT - time.monotonic()))
    # a host's needs with a stand-in are waited for NEEDS_GRACE at most, not ATTENTION_WAIT; those of a
    # host that does not answer not at all: they are not told
    for compute, read in needs.items():
        if reads[compute].result is not None and reads[compute].result[0] is True:
            read.join(max(0, started + (ATTENTION_WAIT if stand_ins[compute] is None else NEEDS_GRACE) - time.monotonic()))
    for compute, read in reads.items():
        compute.attention = scans[compute].result if compute in scans else None
        # this load's read if it ended, else the stand-in
        compute.needs = (stand_ins[compute] if needs[compute].is_alive() else needs[compute].result) \
            if compute in needs else None
        if read.result is not None:
            compute.status, compute.connection_error, compute.shown_capacity, compute.read_uuid = read.result
            compute.slow = read.compute.slow
            if compute.status is not True:  # what it said before it stopped answering is not told
                compute.attention = compute.needs = None
        else:
            compute.status, compute.shown_capacity, compute.read_uuid, compute.attention = False, None, "", None
            compute.slow = True
            compute.needs = None
            compute.connection_error = _("The host did not answer within %(seconds)s seconds") % {"seconds": LIST_WAIT}


def capacity_summary(branch):
    """Sum allocations and weight recent usage by physical capacity."""
    members = branch.get("members", [])
    readings = [(host.shown_capacity, sample) for host, sample in members if host.shown_capacity]
    result = {"name": branch["name"], "query": branch["query"], "hosts": len(members),
              "reporting": len(readings), "running": sum(g["vms"]["running"] for g, _ in readings),
              "vms": sum(g["vm_count"] for g, _ in readings)}
    for metric, capacity, allocation in (("cpu", "cpus", "vcpus"), ("memory", "memory", "assigned")):
        total = sum(g[capacity] for g, _ in readings)
        values = [getattr(sample, metric, None) for _, sample in readings]
        usage = None
        if total and None not in values:
            usage = round(sum(value * g[capacity] for value, (g, _) in zip(values, readings)) / total, 1)
        result[metric] = {"total": total, "assigned": sum(g[allocation]["all"] for g, _ in readings), "usage": usage}
    return result


@superuser_only
def computes(request):
    """The computes, with what each has given its VMs, and the totals of the
    ones the panel reaches."""
    computes = list(Compute.objects.order_by("name").prefetch_related("tags"))
    summary = "cluster" not in request.GET and ("customer" in request.GET or "inventory" in request.GET)
    navigation = fleet_tree.tree(request, computes, summarize=summary)
    computes = fleet_tree.scoped(request, computes)
    if summary:
        children = navigation["branches"]
        if "site" in request.GET:
            children = [site for org in children for site in org["children"]]
        if "customer" in request.GET:
            children = next((branch["children"] for branch in children if branch["active"]), [])
        read_hosts(computes)
        return render(request, "computes/summary.html", {
            **navigation, "summaries": [capacity_summary(branch) for branch in children],
            "level": _("Cluster") if "site" in request.GET else _("Site") if "customer" in request.GET else _("Organization"),
        })
    totals = {"hosts": len(computes), "connected": 0, "vms": 0, "running": 0,
              "vcpus": 0, "cpus": 0, "assigned": 0, "memory": 0}
    read_hosts(computes, attention=True)
    for compute in computes:
        compute.connection_name = CONNECTIONS.get(compute.type, "")
        if compute.status is True:
            diagnostics.record_success(compute)
        if compute.read_uuid:
            # one added before host UUIDs were kept (Compute.clean); none for a second record of a host
            with suppress(IntegrityError):
                compute.record_host(compute.read_uuid)
        given = compute.shown_capacity
        totals["connected"] += compute.status is True
        if given:
            totals["vms"] += given["vm_count"]
            totals["running"] += given["vms"]["running"]
            totals["vcpus"] += given["vcpus"]["all"]
            totals["cpus"] += given["cpus"]
            totals["assigned"] += given["assigned"]["all"]
            totals["memory"] += given["memory"]
    if request.user.is_superuser:
        open_ = {}
        for alarm in HostAlarm.objects.filter(resolved_at=None, compute__in=computes).order_by("-opened_at"):
            open_.setdefault(alarm.compute_id, []).append(alarm)
        for compute in computes:
            compute.alarms = open_.get(compute.pk, [])
    if navigation.get("active_cluster"):
        if request.user.is_superuser:
            cluster = Cluster.objects.get(pk=navigation["active_cluster"])
            navigation["summary"] = availability.summary(cluster, focus.members(cluster))
    return render(request, "computes/list.html",
                  {**navigation, "computes": computes, "clusters": cluster_groups(computes), "totals": totals, "job_resource": claims.bulk_migrate_key(),
                   "tags": Tag.counts(computes), "attention": attention(computes)})


def attention(computes):
    """What wants a look, for the box above the hosts; empty when nothing: the
    computes not answering, their new alarms, their full pools and old snapshots (_read_attention),
    the backup jobs that failed and the backups a schedule did not take in the last 7 days
    (not for a host in maintenance: the operator's choice), the backups missing
    or damaged, and the jobs that ended uncertain or wait for over an hour."""
    week = timezone.now() - timedelta(days=7)
    vms = {(vm.compute_id, vm.name): vm for vm in Instance.objects.filter(compute__in=computes)}
    found = {
        "hosts": [c for c in computes if c.status is not True],
        "alarms": [alarm for c in computes for alarm in getattr(c, "alarms", ()) if alarm.category != "offline" and alarm.acknowledged_at is None],
        "pools": [(c, pool) for c in computes for pool in (c.attention or {}).get("pools", [])],
        "snapshots": [(c, vms.get((c.pk, s["vm"])), s) for c in computes for s in (c.attention or {}).get("snapshots", [])],
        "failed": Operation.objects.filter(kind="backup.create", state=Operation.FAILED, finished_at__gte=week).count(),
        "not_taken": sorted(Counter(run.policy for run in BackupRun.objects.filter(
            day__gte=timezone.localtime(week).date(), state__in=(BackupRun.SKIPPED, BackupRun.FAILED)
        ).select_related("policy") if run.note != say(IN_MAINTENANCE)).items(), key=lambda item: item[0].name),
        "missing": Backup.objects.filter(state=Backup.MISSING).count(),
        "damaged": Backup.objects.filter(state=Backup.READY).exclude(damage=[]).count(),
        "uncertain": Operation.objects.filter(state=Operation.UNCERTAIN).count(),
        "waiting": Operation.objects.filter(state=Operation.QUEUED, created_at__lt=timezone.now() - timedelta(hours=1)).count(),
    }
    found["lacking"] = lacking(computes)
    return found if any(found.values()) else {}


def lacking(computes):
    """[(host, other host, [what])]: what the VMs of a host use (migration_needs) that the other
    host lacks or has otherwise, so that the migration check refuses moving them there: an active
    network, a network filter or one of other rules, a secret (by UUID or usage). Only hosts that
    answer and whose needs were read, and of these only the listings read; a host in maintenance
    is no destination, but its VMs still need one."""
    needs = {c: c.needs for c in computes if c.status is True and c.needs}
    found = []
    for source, need in needs.items():
        for target, other in needs.items():
            if target is source or target.maintenance or need["uses"] is None:  # its VMs not read: no source
                continue
            uses, has, own = need["uses"], other["has"], need["has"]["filters"] or {}
            what = []
            if has["networks"] is not None:
                what.append((gettext_noop("no active network %(names)s"), sorted(set(uses["networks"]) - set(has["networks"]))))
            if has["filters"] is not None:
                what.append((gettext_noop("no network filter %(names)s"), sorted(set(uses["filters"]) - set(has["filters"]))))
                # compared only with the source's own filter: one it lacks too is not another's rules
                what.append((gettext_noop("network filter %(names)s with other rules"),
                             sorted(n for n in uses["filters"] if n in has["filters"] and n in own and has["filters"][n] != own[n])))
            if has["secrets"] is not None:
                usages = {tuple(usage) for usage in has["usages"]}
                what.append((gettext_noop("no secret %(names)s"),
                             sorted([*(set(uses["secrets"]) - set(has["secrets"])),
                                     *(usage for usage_type, usage in uses["usages"] if (usage_type, usage) not in usages)])))
            what = [_(text) % {"names": ", ".join(names)} for text, names in what if names]
            if what:
                found.append((target, source, what))
    return found


@superuser_only
def capacity(request, compute_id):
    """One line of what the compute has given its VMs, as plain text, for the
    new-VM dialog."""
    compute = get_object_or_404(Compute, pk=compute_id)
    return render(request, "computes/capacity_line.txt", {"given": compute.capacity}, content_type="text/plain; charset=utf-8")


@superuser_only
def overview(request, compute_id):
    """The host's page: whether the panel reaches it, its VMs, what it has
    given them, its load, hardware and software. A host it cannot reach
    keeps the page, with the reason and its connection to edit."""
    compute = get_object_or_404(Compute, pk=compute_id)
    # the connection itself, not a TCP probe: ssh aliases and ProxyJump hosts
    # are not reachable by name and port from here
    context = {"compute": compute, "connected": compute.status is True,
               # in maintenance, the host's latest bulk migration of that maintenance, or one still running:
               # whether its VMs are being moved, or how that ended
               "bulk": Operation.objects.filter(kind="host.bulk_migrate", resource=claims.compute_key(compute.pk))
               .filter(Q(created_at__gte=compute.maintenance_since) | Q(state__in=Operation.ACTIVE))
               .order_by("-created_at").first() if compute.maintenance else None}
    if compute.maintenance:
        from .jobs import brought_away
        from .rounds import round_url

        context.update(away=len(brought_away(compute)), round_url=round_url(compute))
    context.update(lost_copies=LostStart.objects.filter(source=compute, cleared_at=None).count(), lost_since=None if context["connected"] else lost.lost_since(compute))
    context["keeps_room"] = bool(spare.kept(compute))
    context["bulk_running"] = context["bulk"] is not None and context["bulk"].state in Operation.ACTIVE
    if context["connected"]:
        diagnostics.record_success(compute)
        try:
            conn = wvmHostDetails(compute.hostname, compute.login, compute.type)
            hostname, arch, memory, _cpus, processor, uri = conn.get_node_info()
            topology = conn.get_cpu_topology()
            context["host"] = {
                "hostname": hostname, "arch": arch, "memory": memory, "processor": processor, "uri": uri,
                "topology": topology, "ghz": round(topology["mhz"] / 1000, 1),
                "hypervisor": conn.wvm.getType(), "hypervisor_version": conn.get_version(),
                "libvirt_version": conn.get_lib_version(),
                "emulator": conn.get_emulator(arch), "guest_archs": conn.get_hypervisors_domain_types(),
            }
        except libvirtError as error:
            context["read_error"] = str(error)
        context["given"] = shown_capacity(compute)
        context["storage"] = host_pools(compute)
        if compute.maintenance:
            # libvirt starts these itself when the host boots: the panel cannot refuse that
            with suppress(libvirtError):
                context["autostart"] = sorted(dom.name() for dom in compute.proxy.wvm.listAllDomains() if dom.autostart())
    if getattr(request.resolver_match, "url_name", "") == "compute_diagnostics":
        if compute.type == CONN_SSH:
            context["identity"] = diagnostics.identity(compute.hostname)
            if hardware.enabled(compute):
                compute.sample = HostSample.objects.filter(compute=compute).order_by("-at").first()
                context["hardware_enabled"] = True
                compute.sensors = sensors.arranged(compute, compute.sample)
            if request.method == "POST" and "measure" not in request.POST:
                context["system"] = diagnostics.system_info(compute)
        if request.method == "POST" and "measure" in request.POST:
            context["speed"] = speed.measure(compute)
        context.update(starts=speed.starts(compute), starts_long=speed.LONG,
                       answered=HostSample.objects.filter(compute=compute, answer_ms__isnull=False).order_by("-at").values_list("answer_ms", flat=True).first())
        if not context["connected"]:
            context["hint"] = diagnostics.hint(compute.connection_error)
        return render(request, "computes/diagnostics.html", context)
    # the load of the last hour, before the page's own readings: when, CPU % and memory %
    context["load"] = [[round(at.timestamp()), cpu, memory] for at, cpu, memory in HostSample.objects.filter(
        compute=compute, at__gte=timezone.now() - timedelta(hours=1)).order_by("at").values_list("at", "cpu", "memory")]
    context.update(fleet_tree.detail(request, compute))
    return render(request, "overview.html", context)


@superuser_only
def instances(request, compute_id):
    compute = get_object_or_404(Compute, pk=compute_id)
    # read first: the poll's first answer then tells a change made while the page was read
    states = vm_states(request.user, [compute])
    utils.refresh_instance_database(compute)
    instances = list(Instance.objects.filter(compute=compute).order_by("name").prefetch_related("userinstance_set__user", "tags"))
    read_list_rows(instances, [compute])
    # the VM list's own list, of this host's VMs
    return render(
        request, "computes/instances.html",
        {"compute": compute, "one_host": compute, "show_hosts": True, "job_resource": claims.compute_key(compute.id),
         **vm_list_context(request, instances, reverse("instances:states") + f"?compute={compute.id}", states)},
    )


def read_fleet(request=None, *, cluster=None, leaving=False):
    """The computes; those the panel reads now, {pk: compute}, read side by
    side and bounded (one that does not answer is left out); their VMs, with
    their info; what each gives its running VMs, {pk: [memory KiB, vCPUs]};
    the memory KiB its running and paused VMs, also those the panel does not
    list, leave of its memory, {pk: KiB}; and its size, {pk: (memory KiB,
    CPUs)}. Where a resource pool refuses, the room is what it has left (computes.pool.for_plans); leaving: for VMs that a host in
    maintenance gives away."""
    computes = list(Compute.objects.order_by("name"))
    if cluster is not None:
        computes = [host for host in computes if cluster.contains(host)]
    if request is not None:
        computes = fleet_tree.scoped(request, computes)
    read_hosts(computes)
    hosts = {compute.pk: compute for compute in computes if compute.status is True and compute.shown_capacity}
    if cluster is None:
        for compute in hosts.values():
            utils.refresh_instance_database(compute)
    instances = list(Instance.objects.filter(compute__in=hosts).order_by("name"))
    read_list_rows(instances, hosts.values())
    loads = {pk: [0, 0] for pk in hosts}
    for instance in instances:
        if instance.info and instance.info[0] == 1:
            loads[instance.compute_id][0] += instance.info[2]
            loads[instance.compute_id][1] += instance.info[3]
    room = {pk: (compute.shown_capacity["memory"] - compute.shown_capacity["assigned"]["running"]) // 1024
            for pk, compute in hosts.items()}
    sizes = {pk: (compute.shown_capacity["memory"] // 1024, compute.shown_capacity["cpus"]) for pk, compute in hosts.items()}
    return computes, hosts, instances, loads, pool.for_plans(hosts, instances, room, leaving), sizes


def said_once(refusals):
    """Why none of the hosts takes a VM: a reason several have is told once, and without their names when all have it."""
    reasons = {}
    for host, refusal in refusals.items():
        reasons.setdefault(str(refusal), []).append(host.name)
    if len(refusals) > 1 and len(reasons) == 1:
        return next(iter(reasons))
    return "; ".join(f"{', '.join(names)}: {reason.rstrip('.')}" for reason, names in reasons.items())


@superuser_only
def bulk_migrate(request, compute_id):
    """Migrates the chosen VMs of the host in one job, for the host's
    maintenance: a migrate job each, the chosen number at once; a running VM
    live, a shut-off one offline. They go to one host, or are spread over the
    others (computes.balance.spread), where the page shows each one going: a
    VM ticked or unticked then makes the spread again, as the form sends the
    VMs it showed ("shown") and the ticked ones ("vm"). A VM with a disk file
    the hosts do not share is not offered: it takes a copy, chosen on its
    own Migrate tab.

    Asked from the host's "Put in maintenance" ("maintenance"), the page
    puts the host in maintenance with the job, in one transaction: with
    the job admitted, or not at all."""
    from computes.apart import Apart, neighbours
    from computes.balance import spread
    from computes.jobs import parallel_limit
    from computes.reach import Reach

    compute = get_object_or_404(Compute, pk=compute_id)
    # a host in maintenance takes no VM (Compute.refuse_new_vms)
    targets = list(Compute.objects.exclude(pk=compute.pk).filter(maintenance_since=None).order_by("name"))
    if request.method == "POST":
        chosen = request.POST.getlist("instance")
        if request.POST.get("spread"):
            moves, again = list(zip(chosen, request.POST.getlist("target"))), "spread"
        else:
            # the destination the form showed, not another one taken in its place
            target = get_object_or_404(Compute.objects.exclude(pk=compute.pk), pk=request.POST.get("target", "") or None)
            moves, again = [(pk, target.pk) for pk in chosen], target.pk
        entering = request.POST.get("maintenance") == "on"
        raw = {"compute": compute.pk, "parallel": request.POST.get("parallel", ""), "moves": moves, "maintenance": entering}
        key = request.POST.get("submission_key", "")
        try:
            with transaction.atomic():
                Compute.objects.select_for_update().filter(pk=compute.pk).first()  # one maintenance change at a time
                # a form sent again finds its job: it does not put back a host taken out of maintenance since;
                # one sent after its key expired makes a new job, and puts it in maintenance with it
                found = Operation.objects.filter(user=request.user, submission_key=key).values_list("pk", flat=True).first()
                op = jobs.submit("host.bulk_migrate", request.user, raw, key)
                if entering and op.pk != found:
                    with audit(request, compute, f"Compute {compute.name}", "maintenance on"):
                        Compute.objects.filter(pk=compute.pk).update(maintenance_since=op.created_at)
        except claims.Busy as busy:
            messages.error(request, busy_message(busy, request.user))
        except (ValueError, jobs.SubmissionConflict, libvirtError) as err:
            messages.error(request, error_text(request, err))
        else:
            jobs.remember_job(request, op)
            return redirect("instances", compute.pk)
        return redirect(reverse("bulk_migrate", args=[compute.pk]) + f"?target={again}"
                        + ("&maintenance=on" if entering else ""))

    entering = request.GET.get("maintenance") == "on" and not compute.maintenance
    reach = Reach(request)
    spreading = len(targets) > 1 and request.GET.get("target", "spread") == "spread"
    utils.refresh_instance_database(compute)
    instances = list(Instance.objects.filter(compute=compute).order_by("name").prefetch_related("tags"))
    read_list_rows(instances, [compute])
    tags = sorted({tag.name for instance in instances for tag in instance.tags.all()})
    if not spreading:
        target = next((t for t in targets if str(t.pk) == request.GET.get("target")), targets[0] if targets else None)
        homes = focus.homes() if target else {}
        for instance in instances if target else ():
            instance.refusal = reach.refusal(instance, target)
            if not instance.refusal and (names := neighbours(instance, target)):
                instance.note = _("To be kept apart from %(names)s there") % {"names": ", ".join(names)}
            if not instance.refusal and target.pk not in homes.get(instance.pk, {target.pk}):
                instance.note = _("Leaves its redundancy group: it is not redundant there")
        return render(request, "computes/bulk_migrate.html",
                      {"compute": compute, "targets": targets, "target": target, "instances": instances, "tags": tags,
                       "parallel": range(1, parallel_limit() + 1), "entering": entering})

    # the other hosts' loads: the VMs of this one are read above, also when its capacity cannot be
    _computes, hosts, _instances, loads, room, sizes = read_fleet(leaving=bool(compute.maintenance))
    others = {pk: host for pk, host in hosts.items() if pk != compute.pk and not host.maintenance}
    shown, ticked = request.GET.getlist("shown"), request.GET.getlist("vm")
    vms = []
    for instance in instances:
        refusals = {host: reach.refusal(instance, host) for host in others.values()}
        can_go = {host.pk for host, refusal in refusals.items() if refusal is None}
        if not can_go:
            instance.refusal = said_once(refusals)
            continue
        instance.refusal = None
        shut_off = bool(instance.info) and instance.info[0] == 5
        # at first the VMs that are not shut off, as with one destination; then the ticked ones
        if instance.info and (str(instance.pk) in ticked if shown else not shut_off):
            vms.append((instance.pk, instance.info[2], instance.info[3], not shut_off, can_go))
    apart = Apart.read()
    placed, _after = spread({pk: loads[pk] for pk in others}, vms, room.only(others), sizes, apart)
    for instance in instances:
        instance.target = others.get(placed.get(instance.pk))
        if instance.target is None and any(vm[0] == instance.pk for vm in vms):
            instance.note = _("No other host has room for it")
        elif instance.target and apart.leaves(instance.pk, instance.target.pk):
            instance.note = _("Leaves its redundancy group: it is not redundant there")
        elif instance.target and apart.clashes(instance.pk, instance.target.pk):
            instance.note = _("Beside a VM it is to be kept apart from: no other host takes it")
    going = [instance for instance in instances if instance.target]
    return render(request, "computes/bulk_migrate.html",
                  {"compute": compute, "targets": targets, "spreading": True, "instances": instances, "entering": entering,
                   "tags": tags,
                   "all_ticked": len(going) == len([instance for instance in instances if not instance.refusal]),
                   "shut_off_ticked": any(instance.info[0] == 5 for instance in going),
                   "unreachable": [host for host in targets if host.pk not in others],
                   "parallel": range(1, parallel_limit() + 1)})


@superuser_only
def auto_balance(request, cluster_id):
    """The cluster's automatic balancing (computes.automation), at the side of its Balance page."""
    cluster = get_object_or_404(Cluster, pk=cluster_id)
    if request.method == "GET":
        return render(request, "computes/auto_balance.html", {"cluster": cluster, "automation": cluster.automation})
    on = request.POST.get("balance") == "on"
    with audit(request, None, f"Cluster {cluster}", f"automation: balance {'on' if on else 'off'}"):
        Cluster.objects.filter(pk=cluster.pk).update(automation={
            "balance": on, "owner": request.user.pk, "changed": timezone.now().timestamp(), "last_move": cluster.automation.get("last_move", 0)})
    messages.success(request, _("Cluster automation settings saved."))
    return redirect(reverse("balance") + "?" + urlencode({"site": cluster.datacenter, "customer": cluster.customer, "cluster": cluster.name}))


@superuser_only
def balance(request):
    """Proposes migrations of running VMs that even out the share of their
    memory, then of their CPUs, the hosts give their running VMs
    (computes.balance), and
    runs the proposal shown in one job. A VM unticked stays where it is and
    the proposal is made again without it: the form sends the VMs it showed
    ("shown") and the ticked ones ("vm")."""
    from computes.apart import Apart
    from computes.balance import propose
    from computes.jobs import parallel_limit
    from computes.reach import Reach

    if request.method == "POST":
        moves = zip(request.POST.getlist("instance"), request.POST.getlist("source"), request.POST.getlist("target"))
        raw = {"parallel": request.POST.get("parallel", ""), "moves": list(moves)}
        try:
            op = jobs.submit("host.balance", request.user, raw, request.POST.get("submission_key", ""))
        except claims.Busy as busy:
            messages.error(request, busy_message(busy, request.user))
        except (ValueError, jobs.SubmissionConflict, libvirtError) as err:
            messages.error(request, error_text(request, err))
        else:
            jobs.remember_job(request, op)
            return redirect("computes")
        return redirect("balance")

    scope = {k: request.GET[k] for k in ("site", "customer", "cluster", "node") if k in request.GET}
    computes, hosts, instances, loads, room, sizes = read_fleet(request)
    summaries = fleet_tree.cluster_totals(scope, computes, instances, loads, sizes)
    hosts = {pk: host for pk, host in hosts.items() if not host.maintenance}
    teams = cluster_groups(hosts.values())
    peers = {host.pk: team for team in teams for host in team}
    running = [instance for instance in instances
               if instance.info and instance.info[0] == 1 and instance.compute_id in peers]
    pinned = set(request.GET.getlist("shown")) - set(request.GET.getlist("vm"))
    reach = Reach(request)
    by_pk = {instance.pk: instance for instance in running}
    plans, moves, after, stuck = [], [], loads.copy(), []
    apart = Apart.read()
    for team in teams:
        ids, stays = {host.pk for host in team}, set(focus.staying(list(team)).values_list("pk", flat=True))
        candidates = []
        for vm in running:
            if vm.compute_id not in ids or str(vm.pk) in pinned:
                continue
            if vm.pk in stays:
                stuck.append((vm, [(_("It is set to stay on its host"), [])]))
                continue
            refusals = {h.name: reach.refusal(vm, h) for h in team if h.pk != vm.compute_id}
            targets = {h.pk for h in team if h.pk != vm.compute_id and refusals[h.name] is None}
            if not targets:
                reasons = {}  # why, once for the hosts it is true of
                for name, reason in refusals.items():
                    reasons.setdefault(str(reason), []).append(name)
                stuck.append((vm, [(reason, names) for reason, names in reasons.items()]))
            if targets:
                candidates.append((vm.pk, vm.compute_id, vm.info[2], vm.info[3], targets))
        plan, projected = propose({pk: loads[pk] for pk in ids}, candidates,
                                  room.only(ids), {pk: sizes[pk] for pk in ids}, apart)
        if not plan:
            continue
        affected = {pk for _, src, dst in plan for pk in (src, dst)}
        plans.append({"placement": team[0].placement, "hosts": [h for h in team if h.pk in affected],
                      "moves": [by_pk[vm] for vm, _, _ in plan]})
        moves.extend(plan)
        after.update(projected)
    # the bars: the share of each host's memory before and after
    for pk, compute in hosts.items():
        compute.before, compute.after, compute.size = loads[pk], after[pk], sizes[pk]
        compute.bars = [min(load[0] * 100 / max(sizes[pk][0], 1), 100) for load in (loads[pk], after[pk])]
    for vm, _source, target in moves:
        by_pk[vm].target = hosts[target]
    navigation = fleet_tree.tree(request, list(Compute.objects.all())) if scope else {}
    if navigation.get("active_cluster"):
        cluster = Cluster.objects.get(pk=navigation["active_cluster"])
        navigation.update(automation=cluster.automation, cluster=cluster)
    return render(request, "computes/balance.html", {
        **navigation,
        "hosts": hosts.values(), "plans": plans, "stuck": stuck, "candidates": bool(running) and len(stuck) < len(running), "paired": any(len(team) > 1 for team in teams), "scope": scope, "summaries": summaries,
        "scope_query": urlencode(scope),
        "moves": [by_pk[vm] for vm, _source, _target in moves],
        "pinned": [instance for instance in running if str(instance.pk) in pinned],
        "parallel": range(1, parallel_limit() + 1)})


def show_form(request, form, **context):
    return render(request, "computes/form.html", {"form": form, "panel_key": hostkeys.command(form.instance.hostname or ""), "no_ipmi": tools.no_ipmi(form.instance), "panel_ipmi": shutil.which("ipmitool"), **form.placements(), **context})


def test_connection(request, form):
    host = form.instance
    with utils.hosts_lock(host if host.pk else None):
        if form.is_valid():
            if host.pk and not {"hostname", "login", "type"}.intersection(form.changed_data) and not host.unreachable:
                host.retire_connection()
                try:
                    host.host_uuid = host.proxy.host_uuid()
                except libvirtError as exc:
                    host.unreachable = str(exc)
            if host.unreachable or not host.host_uuid:
                messages.error(request, diagnostics.hint(host.unreachable))
            else:
                messages.success(request, _("SSH and libvirt connected. No changes were saved."))
    return show_form(request, form, checked=diagnostics.identity(host.hostname or ""))


def saved(request, form):
    """Tells that the panel cannot connect to the compute the form saved, and why (Compute.clean). Beside a list
    (vm_panel.js) the form closes, and the list, read again, tells it."""
    if form.instance.unreachable:
        messages.warning(request, _("The host was saved, but the panel cannot connect to it: %(error)s")
                         % {"error": form.instance.unreachable})
    if request.in_panel:
        return render(request, "panel_done.html")
    return redirect(reverse("computes"))


def in_scope(request):
    """The cluster of the inventory's branch the page was opened from, or None."""
    names = {field: request.GET[key] for key, field in (("customer", "customer"), ("site", "datacenter"), ("cluster", "name")) if key in request.GET}
    found = Cluster.objects.filter(**names)[:2] if names else ()
    return found[0] if len(found) == 1 else None


@sensitive_post_parameters()
@superuser_only
@panel_form
def compute_create(request):
    testing = "test_ssh" in request.POST
    form = HostForm(request.POST or None, testing=testing, initial={"placement": in_scope(request)})
    if testing:
        return test_connection(request, form)
    if request.method == "POST":
        with utils.hosts_lock():
            if form.is_valid():
                compute = form.instance
                with audit(request, compute, f"Compute {compute.name} ({compute.hostname})", "add"):
                    form.save()
                    redundancy.tidy()
                return saved(request, form)

    return show_form(request, form)


@sensitive_post_parameters()
@superuser_only
@panel_form
def compute_update(request, compute_id):
    compute = get_object_or_404(Compute, pk=compute_id)

    subject = f"Compute {compute.name} ({compute.hostname})"
    before, place = snapshot(compute), compute.placement
    if "test_ssh" in request.POST:
        return test_connection(request, HostForm(request.POST, instance=compute, testing=True))
    form = HostForm(request.POST or None, instance=compute)
    if request.method == "POST":
        # held as a delete holds it: a job on the compute keeps the host it was admitted for
        with audit(request, compute, subject, "change") as entry, utils.hosts_lock(compute):
            entry.skip = True  # a refused form changes nothing
            if form.is_valid():
                form.save()
                redundancy.tidy()
                fields = changed_fields(before, snapshot(compute))
                if compute.placement != place:
                    fields = [field for field in fields if field not in ("datacenter", "customer", "cluster")]
                    fields.append(f"placement {place} → {compute.placement}")
                entry.action = "change " + ", ".join(fields)
                entry.skip = not fields
        if form.is_valid():
            return saved(request, form)

    return show_form(request, form)


@require_POST
@superuser_only
def maintenance(request, compute_id):
    """Puts the host in maintenance or takes it out (Compute.maintenance), as
    the form asks: the state it names, not the other one of the moment, so
    a second page sent meanwhile does not turn it back."""
    compute = get_object_or_404(Compute, pk=compute_id)
    wanted = request.POST.get("maintenance") == "on"
    action = "maintenance on" if wanted else "maintenance off"
    with audit(request, compute, f"Compute {compute.name}", action):
        if wanted:  # already in maintenance: since then still
            Compute.objects.filter(pk=compute.pk, maintenance_since=None).update(maintenance_since=timezone.now())
        else:
            Compute.objects.filter(pk=compute.pk).update(maintenance_since=None)
    return redirect("overview", compute.pk)


@superuser_only
def compute_delete(request, compute_id):
    compute = get_object_or_404(Compute, pk=compute_id)
    if request.method == "POST":
        with audit(request, compute, f"Compute {compute.name} ({compute.hostname})", "delete"):
            deleted, _rows = compute.delete()
        if deleted:  # not by another request just before
            messages.success(request, _("Host %(host)s removed from the panel") % {"host": compute.name})
        return redirect("computes")

    return render(
        request,
        "common/confirm_delete.html",
        {"object": compute, "action": _("Remove from panel"),
         "question": _("Remove %(host)s from the panel?") % {"host": compute.name},
         "consequence": _("Its VMs keep running on the host and leave the panel. Their owners are kept for "
                          "%(days)s days and come back if the host is added again.")
                        % {"days": getattr(settings, "INSTANCE_OWNERSHIP_RETENTION_DAYS", 30)}},
    )


def compute_graph(request, compute_id):
    """
    :param request:
    :param compute_id:
    :return:
    """
    comp_mgr = ComputeManager(compute_id)
    data = comp_mgr.compute_graph(request.GET.get("cpu_sample"))
    if request.user.is_superuser and request.GET.get("topology"):
        values = json.loads(data)
        with suppress(libvirtError):
            values["topology"] = comp_mgr.compute.proxy.get_cpu_topology()
        return JsonResponse(values)
    if request.user.is_superuser and request.GET.get("disk_io"):
        values = json.loads(data)
        previous = comp_mgr.sample(request.GET.get("io_sample"), IO_SAMPLE_SIGNER)
        try:
            values["disk_io"], reading = live_reading(comp_mgr.compute.proxy.wvm, previous, comp_mgr.compute.busy_vms)
            values["io_sample"] = IO_SAMPLE_SIGNER.sign_object({"compute": comp_mgr.compute.id, **reading})
        except libvirtError:
            values["disk_io"] = None
        return JsonResponse(values)

    return HttpResponse(data, content_type="application/json")


def get_compute_disk_buses(request, compute_id, arch, machine, disk):
    """
    :param request:
    :param compute_id:
    :param arch:
    :param machine:
    :param disk:
    :return:
    """
    comp_mgr = ComputeManager(compute_id)
    try:
        return HttpResponse(comp_mgr.get_disk_buses(arch, machine, disk), content_type="application/json")
    except libvirtError as err:
        return read_failed(comp_mgr.compute, "disk buses", err)


def get_compute_machine_types(request, compute_id, arch):
    """
    :param request:
    :param compute_id:
    :param arch:
    :return:
    """
    comp_mgr = ComputeManager(compute_id)
    try:
        return HttpResponse(comp_mgr.get_machine_types(arch), content_type="application/json")
    except libvirtError as err:
        return read_failed(comp_mgr.compute, "machine types", err)


def read_failed(compute, what, err):
    """A list the new VM form loads that the host did not give: not 200 with
    an empty list, which the form cannot tell from none."""
    logger.warning("Reading the %s of compute %s failed: %s", what, compute.name, err)
    return JsonResponse({"error": str(err)}, status=400)


class ComputeManager:
    def __init__(self, compute_id):
        self.compute = get_object_or_404(Compute, pk=compute_id)

    def get_machine_types(self, arch):
        return json.dumps({"machines": self.compute.proxy.get_machine_types(arch)})

    def get_disk_buses(self, arch, machine, disk):
        data = dict()
        disk_device_types = self.compute.proxy.get_disk_device_types(arch, machine)

        if disk in disk_device_types:
            if disk == "disk":
                data["bus"] = sorted(self.compute.proxy.get_disk_bus_types(arch, machine))
            elif disk == "cdrom":
                data["bus"] = ["ide", "sata", "scsi"]
            elif disk == "floppy":
                data["bus"] = ["fdc"]
            elif disk == "lun":
                data["bus"] = ["scsi"]

        return json.dumps(data)

    def sample(self, token, signer):
        """The reading in a token of this compute's graph, or None when there
        is none, it is altered or too old."""
        if not token:
            return None
        try:
            data = signer.unsign_object(token, max_age=CPU_SAMPLE_MAX_AGE)
        except signing.BadSignature:
            return None
        return data if data.get("compute") == self.compute.id else None

    def _cpu_sample(self, token):
        data = self.sample(token, CPU_SAMPLE_SIGNER)
        return data and (data["idle"], data["total"], data["time"])

    def compute_graph(self, cpu_sample=None):
        result = {"cpudata": None, "memdata": {"total": None, "usage": None}, "timeline": timezone.localtime().strftime("%H:%M:%S")}
        try:
            conn = wvmHostDetails(
                self.compute.hostname,
                self.compute.login,
                self.compute.type,
            )
            cpu = conn.get_cpu_usage(previous=self._cpu_sample(cpu_sample))
            idle, total, taken = cpu["sample"]
            result = {
                "cpudata": cpu["usage"],
                "memdata": conn.get_memory_usage(),
                "timeline": timezone.localtime().strftime("%H:%M:%S"),  # the panel's time, as the VM charts
                "window": round(cpu["window"], 1),
                "cpu_sample": CPU_SAMPLE_SIGNER.sign_object(
                    {"compute": self.compute.id, "idle": idle, "total": total, "time": taken}
                ),
            }
        except libvirtError:
            pass

        return json.dumps(result)
