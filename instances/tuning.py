"""Reads the persistent definition only. Its fixes (fixes.py) are applied from the VM's settings."""
import contextlib
from hashlib import sha256
import re
import time

from django.contrib import messages
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods
from libvirt import libvirtError
from lxml import etree

from admin.decorators import superuser_only
from computes.models import Compute
from vrtManager import util
from vrtManager.connection import wvmConnect
from .dashboard import latest
from logs.audit import audit_vm
from molnheim.middleware import same_origin_referer
from operations.models import Operation
from .models import Instance
from .usage import sizing

WARNINGS = {"volume", "media", "block", "network", "CPU", "RAM"}  # the kinds that are more than a recommendation (tuning_checks.html)


def advisory_checks(vm):
    """What to weigh rather than to mend. Uses inventory history for peers so opening one VM never probes other hosts."""
    from django.db.models import Max
    from .models import SavedConfig

    root = etree.fromstring(vm.inst_xml, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    machine = root.find("os/type")
    name = machine.get("machine", "") if machine is not None else ""
    if name == "pc" or name.startswith("pc-i440fx-"):
        yield "i440FX", name, "xmledit", _(
            "Consider Q35 for new PCIe guests. Keep a working i440FX guest on its tested machine type until you have tested boot, IDE devices, PCI addresses and migration on a copy.")
    cpu = root.find("cpu")
    if cpu is not None:
        required = sorted(cpu.xpath("feature[@policy='require']/@name"))
        if required:
            yield "Required CPU features", ", ".join(required), "processor", _(
                "Check that every migration destination supports these required CPU features before moving the VM. Keep features the guest needs.")
        if cpu.get("mode") in ("host-passthrough", "maximum"):
            yield "Host-specific CPU", cpu.get("mode"), "processor", _(
                "For migration between different processors, test a named CPU model supported by all hosts.")
    if vm.agent_issue == "disconnected":
        yield "agent-offline", "disconnected", "advanced", _(
            "The channel exists, but the host cannot read guest IP addresses or OS details. If the VM has finished booting, check the service inside the guest.")
    ports = root.xpath("devices/interface/virtualport[@type='openvswitch']/parameters/@interfaceid")
    if ports:
        latest = SavedConfig.objects.exclude(instance__uuid=vm.uuid).filter(
            instance__is_template=False).order_by().values("instance").annotate(last=Max("pk")).values("last")
        peers = SavedConfig.objects.filter(pk__in=latest)
        for port in set(ports):
            if port and (ports.count(port) > 1 or peers.filter(xml__icontains=port).exists()):
                yield SHARED_PORT + port, port, "xmledit", _(
                    "This ID appears more than once in saved configurations. Verify the live ports and controller bindings before assigning a unique ID to each interface.")


def findings(xml):
    root = etree.fromstring(xml, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    description = (root.findtext("description") or "").lower()
    if "windows" in description or root.xpath("//*[local-name()='os' and contains(@id, 'microsoft.com/win')]"):
        if root.find("./features/hyperv") is None and root.get("type") != "qemu":  # KVM's, not an emulated CPU's
            yield "Windows", "Hyper-V", "xmledit", _("This VM has no Hyper-V features configured. Windows can use them to read the clock with less CPU overhead. Before enabling them in the VM XML, check that every migration host supports the same features.")
        if root.find("./devices/video/model[@type='cirrus']") is not None:
            yield "Video", "Cirrus", "video", _("Cirrus can limit screen resolution. If the console is hard to use, install the guest driver for a newer display adapter before switching.")
    if root.findtext("on_crash") == "restart":
        yield "on_crash", "restart", "advanced", _("Automatic restart can repeat a crash. Choose destroy to leave the VM off for investigation. Its disks are kept. Keep restart if automatic recovery is required.")
    for disk in root.findall("./devices/disk"):  # as vrtManager.instance.snapshots.check_snapshot_disks
        target = disk.find("target")
        if target is None:
            continue
        key = "snapshot-" + target.get("dev", "")
        if disk.get("device") in ("cdrom", "floppy"):
            if disk.xpath("source/@file|source/@dev|source/@name|source/@volume"):
                yield key, "media", "disks", _("External snapshots need this drive empty.")
        elif disk.get("type", "file") == "volume":
            yield key, "volume", "disks", _(
                "External snapshots need a disk named by its file. This one names a volume of a storage pool: naming its file instead changes no data.")
        elif disk.get("type", "file") != "file":
            yield key, disk.get("type", ""), "disks", _("External snapshots need a disk that is a file. This one is not.")
    for disk in root.findall("./devices/disk[@device='disk']/target"):
        bus = disk.get("bus")
        if bus in ("ide", "sata"):
            yield "disk-" + disk.get("dev", ""), bus, "disks", _(
                "This disk uses an emulated controller. VirtIO can reduce CPU use during disk access. Install the VirtIO driver first or the VM may fail to boot.")
    for nic in root.findall("./devices/interface"):
        model = nic.find("model")
        mac = nic.find("mac")
        if model is not None and model.get("type") in ("e1000", "e1000e", "rtl8139", "ne2k_pci"):
            name = mac.get("address") if mac is not None else None
            if name:
                yield "nic-" + name, model.get("type"), "network", _(
                    "VirtIO can reduce CPU use during network transfers. Install the driver first and verify the IP settings after switching adapters.")
    if root.find("./devices/channel/target[@name='org.qemu.guest_agent.0']") is None:
        yield "guest-agent", "—", "options", _("The guest agent channel is missing. Enable it and run the QEMU guest agent inside the VM so the host can read guest IP addresses.")


def migration_volumes(destination, definitions):
    """Check named disks against a selected destination, never against a guessed host."""
    volumes = {}
    for xml in definitions:
        root = etree.fromstring(xml, parser=etree.XMLParser(resolve_entities=False, no_network=True))
        for disk in root.xpath("./devices/disk[@type='volume'][@device='disk'][source/@pool and source/@volume]"):
            source = disk.find("source")
            target = disk.find("target")
            key = (target.get("dev") if target is not None else "?", source.get("pool") + "/" + source.get("volume"))
            volumes[key] = etree.tostring(disk)
    if not volumes:
        return []
    return [(target, label) for target, label in destination.missing_disks(volumes.values())
            if isinstance(label, str) and (target, label) in volumes]


def signature(vm, key, value):
    return sha256(f"v1/{vm.uuid}/{key}/{value}".encode()).hexdigest()


def pressure(samples):
    if len(samples) != 4 or not 0 <= time.time() - samples[-1][0] <= 900:
        return
    loads = []
    for (start, before, cores, _free), (end, after, count, _remaining) in zip(samples, samples[1:]):
        if not 240 <= end - start <= 720 or cores != count or after < before:
            return
        loads.append((after - before) / (end - start) / count / 1e7)
    if min(loads) >= 90:
        # xgettext:no-python-format
        yield "CPU", "≥90%", "graphics", _("The VM used at least 90% of its vCPU capacity for three intervals. Check busy processes before adding vCPUs.")
    if all(row[3] is not None and row[3] < 10 for row in samples):
        # xgettext:no-python-format
        yield "RAM", "<10%", "graphics", _("The guest reported less than 10% usable memory in four samples. Check for swapping before adding RAM.")


def host_software(host):
    """The QEMU a host runs VMs with: what a migration between two of them needs alike."""
    conn = wvmConnect(host.hostname, host.login, host.password, host.type)
    arch = util.get_xml_path(conn.get_cap_xml(), "/capabilities/host/cpu/arch")
    machines = [machine for machine in conn.get_all_machine_types(arch) if re.fullmatch(r"pc-q35-\d+\.\d+", machine)]
    return {"arch": arch, "emulator": conn.get_emulator(arch), "number": conn.wvm.getVersion(), "qemu": conn.get_version(),
            "libvirt": conn.get_lib_version(),
            "machine": max(machines, key=lambda name: [int(part) for part in name.rpartition("-")[2].split(".")], default="")}


@superuser_only
@require_GET
def host_qemu(request):
    """The Host Resources tab's table of the hosts' QEMU, read from the hosts after the page loads."""
    from computes.views import read_hosts

    hosts = sorted(Compute.objects.prefetch_related("tags"), key=lambda h: (h.site_name, h.customer, h.cluster, h.name))
    read_hosts(hosts)
    for host in hosts:
        host.software = None
        if host.status is True:
            with contextlib.suppress(libvirtError):
                host.software = host_software(host)
    read = [host for host in hosts if host.software]
    for host in read:
        peers = [peer for peer in read if peer.placement == host.placement and peer.software["arch"] == host.software["arch"]]
        host.older = host.software["number"] < max(peer.software["number"] for peer in peers)
        host.elsewhere = len({peer.software["emulator"] for peer in peers}) > 1
    return render(request, "host_qemu.html", {"hosts": hosts})


@superuser_only
@require_GET
def tuning(request):
    tab = request.GET.get("tab")
    if tab == "hosts":
        hosts = sorted(latest(), key=lambda h: (h.site_name, h.customer, h.cluster, h.name))
        return render(request, "host_resources.html", {"hosts": hosts, "tab": tab})
    guests = Instance.objects.filter(is_template=False).select_related("compute").order_by("name")
    from computes.jobs import parallel_limit

    return render(request, "tuning.html", {"tab": "resources" if tab == "resources" else "configuration",
                                           "guests": guests, "kinds": KINDS, "batches": parallel_limit() > 0,
                                           "remediating": Operation.objects.filter(kind="instances.remediate", state__in=Operation.ACTIVE).exists()})


# the kinds of findings, to choose all of one at once: (kind_of, its name)
KINDS = [
    ("volume", gettext_lazy("Disk named by a volume")), ("block", gettext_lazy("Disk on a block device")),
    ("network", gettext_lazy("Disk on network storage")), ("media", gettext_lazy("Media in a drive")),
    ("disk", gettext_lazy("Disk on an emulated controller")), ("nic", gettext_lazy("Emulated network card")),
    ("guest-agent", gettext_lazy("No guest agent channel")), ("Windows", gettext_lazy("Windows without Hyper-V features")),
    ("Video", gettext_lazy("Cirrus display")), ("on_crash", gettext_lazy("Automatic restart after a crash")),
    ("CPU", gettext_lazy("Short of CPU")), ("RAM", gettext_lazy("Short of memory")),
    ("Required CPU features", gettext_lazy("Required CPU features")), ("Host-specific CPU", gettext_lazy("Host-specific CPU")),
    ("port", gettext_lazy("Shared Open vSwitch interface ID")), ("oversized-cpu", gettext_lazy("More vCPUs than it uses")),
    ("oversized-memory", gettext_lazy("More memory than it uses")),
]
# changed one VM at a time, not with Remediate chosen: a guest may need a hand after the first, the other is changed inside the guest
ONE_BY_ONE = ("i440FX", "agent-offline")
# the titles of advisory_checks
ADVICE = {
    "i440FX": "i440FX", "Required CPU features": gettext_lazy("Required CPU features"),
    "Host-specific CPU": gettext_lazy("Host-specific CPU"), "agent-offline": gettext_lazy("Guest agent not connected"),
    "oversized-cpu": gettext_lazy("More vCPUs than it uses"), "oversized-memory": gettext_lazy("More memory than it uses"),
}
SHARED_PORT = "Shared Open vSwitch interface ID "


def title_of(key, value):
    """A finding in words: its kind, and the disk, drive or card it is of."""
    kind = kind_of(key, value)
    name = dict(KINDS).get(kind, f"{key} · {value}")
    return f"{name} · {key.partition('-')[2]}" if key.startswith(("snapshot-", "disk-", "nic-")) else str(name)


def kind_of(key, value):
    """The kind of a finding (KINDS)."""
    if key.startswith(SHARED_PORT):
        return "port"
    head = key.partition("-")[0]
    return value if head == "snapshot" else head if head in ("disk", "nic") else key


@superuser_only
@never_cache
@require_http_methods(["GET", "POST"])
def review(request, pk):
    vm = get_object_or_404(Instance, pk=pk, is_template=False)
    try:
        resources = request.GET.get("tab") == "resources"
        checks = list(pressure(vm.tuning_samples)) if resources else list(findings(vm.inst_xml))
        manual = list(sizing(vm)) if resources else list(advisory_checks(vm))
        checks.extend(manual)
    except (libvirtError, etree.XMLSyntaxError):
        return HttpResponse(status=503)
    suggestions = []
    for key, value, tab, text in checks:
        kind = kind_of(key, value)
        title = title_of(key, value)
        if (key, value, tab, text) in manual:
            if key.startswith(SHARED_PORT):
                title = _("Shared Open vSwitch interface ID %(id)s") % {"id": value}
            elif key in ADVICE:
                title = str(ADVICE[key]) if key in ("agent-offline", "oversized-cpu", "oversized-memory") else f"{ADVICE[key]} · {value}"
        suggestions.append((title, value, tab, text, kind, signature(vm, key, value)))
    if request.method == "POST":
        action = request.POST.get("action")
        if action not in ("ack", "restore"):
            return HttpResponse(status=400)
        # a button outside the Health page: it goes back to where it was
        back = redirect(same_origin_referer(request, reverse("instances:instance", args=[pk]))) if "back" in request.POST else None
        match = next((row for row in suggestions if row[-1] == request.POST.get("signature")), None)
        if not match:
            if back:
                messages.info(request, _("The status has already changed."))
            return back or HttpResponse(status=409)
        sign = match[-1]
        value_of = {key: value for key, value, *_rest in checks}
        key = next(key for key, value, *_rest in checks if signature(vm, key, value) == sign)
        with audit_vm(request, vm, f"tuning {action} {key}"), transaction.atomic():
            vm = Instance.objects.select_for_update().get(pk=pk, uuid=vm.uuid)
            if action == "ack":
                vm.tuning_ack[key] = sign
            else:
                vm.tuning_ack.pop(key, None)
            vm.save(update_fields=["tuning_ack"])
            if resources:  # judged by the samples: the VM is not read
                vm.open_findings = [row for row in vm.open_findings if row[0] != key] + ([[key, value_of[key]]] if action == "restore" and key in ("CPU", "RAM") else [])
                vm.save(update_fields=["open_findings"])
            else:
                with contextlib.suppress(libvirtError, etree.XMLSyntaxError):
                    vm.note_findings(vm.inst_xml)
        if back:
            messages.success(request, _("Acknowledged. It can be restored under Health, VM configuration."))
            return back
    visible, muted = [], []
    for row in suggestions:
        (muted if row[-1] in vm.tuning_ack.values() else visible).append(row)
    visible.sort(key=lambda row: row[4] not in WARNINGS)
    return render(request, "tuning_checks.html", {
        "vm": vm, "visible": visible, "muted": muted, "fixable": not vm.compute.read_only, "one_by_one": ONE_BY_ONE})
