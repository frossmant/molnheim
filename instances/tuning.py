"""Read the persistent definition only. Its fixes (fixes.py) are applied from the VM's settings."""
from hashlib import sha256
import time

from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods
from libvirt import libvirtError
from lxml import etree

from admin.decorators import superuser_only
from .dashboard import latest
from logs.audit import audit_vm
from .models import Instance


def findings(xml):
    root = etree.fromstring(xml, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    description = (root.findtext("description") or "").lower()
    if "windows" in description or root.xpath("//*[local-name()='os' and contains(@id, 'microsoft.com/win')]"):
        if root.find("./features/hyperv") is None and root.get("type") != "qemu":  # KVM's, not an emulated CPU's
            yield "Windows", "Hyper-V", "xmledit", _("This VM has no Hyper-V features configured. Windows can use them to read the clock with less CPU overhead. Before enabling them in the VM XML, check that every migration host supports the same features.")
        if root.find("./devices/video/model[@type='cirrus']") is not None:
            yield "Video", "Cirrus", "xmledit", _("Cirrus can limit screen resolution. If the console is hard to use, install the guest driver for a newer display adapter before switching.")
        if root.findtext("on_crash") == "destroy":
            yield "on_crash", "destroy", "options", _("After a crash the VM stays off. Its disks are kept. Choose restart if the service should recover automatically.")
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


@superuser_only
@require_GET
def tuning(request):
    tab = request.GET.get("tab")
    if tab == "hosts":
        hosts = sorted(latest(), key=lambda h: (h.site_name, h.customer, h.cluster, h.name))
        return render(request, "host_resources.html", {"hosts": hosts, "tab": tab})
    guests = Instance.objects.filter(is_template=False).select_related("compute").order_by("name")
    return render(request, "tuning.html", {"tab": "resources" if tab == "resources" else "configuration",
                                           "guests": guests})


@superuser_only
@never_cache
@require_http_methods(["GET", "POST"])
def review(request, pk):
    vm = get_object_or_404(Instance, pk=pk, is_template=False)
    try:
        checks = list(pressure(vm.tuning_samples)) if request.GET.get("tab") == "resources" else list(findings(vm.inst_xml))
    except (libvirtError, etree.XMLSyntaxError):
        return HttpResponse(status=503)
    suggestions = []
    for key, value, tab, text in checks:
        suggestions.append((key, value, tab, text, signature(vm, key, value)))
    if request.method == "POST":
        action = request.POST.get("action")
        if action not in ("ack", "restore"):
            return HttpResponse(status=400)
        match = next((row for row in suggestions if row[-1] == request.POST.get("signature")), None)
        if not match:
            return HttpResponse(status=409)
        key, sign = match[0], match[-1]
        with audit_vm(request, vm, f"tuning {action} {key}"), transaction.atomic():
            vm = Instance.objects.select_for_update().get(pk=pk, uuid=vm.uuid)
            if action == "ack":
                vm.tuning_ack[key] = sign
            else:
                vm.tuning_ack.pop(key, None)
            vm.save(update_fields=["tuning_ack"])
    visible, muted = [], []
    for row in suggestions:
        (muted if vm.tuning_ack.get(row[0]) == row[-1] else visible).append(row)
    return render(request, "tuning_checks.html", {
        "vm": vm, "visible": visible, "muted": muted,
        "fixable": not vm.compute.read_only and any(row[2] != "graphics" for row in visible)})
