"""Read the persistent definition only. Configuration edits stay in the VM editor."""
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
from computes.cluster import groups as cluster_groups
from logs.audit import audit_vm
from .models import Instance


def findings(xml):
    root = etree.fromstring(xml, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    description = (root.findtext("description") or "").lower()
    if "windows" in description or root.xpath("//*[local-name()='os' and contains(@id, 'microsoft.com/win')]"):
        if root.find("./features/hyperv") is None:
            yield "Windows", "Hyper-V", "xmledit", _("Review Hyper-V enlightenments for Windows and check migration compatibility.")
        if root.find("./devices/video/model[@type='cirrus']") is not None:
            yield "Video", "Cirrus", "xmledit", _("Review the legacy display adapter and check guest drivers before switching.")
        if root.findtext("on_crash") == "destroy":
            yield "on_crash", "destroy", "options", _("Review whether the VM should restart after a crash.")
    for disk in root.findall("./devices/disk[@device='disk']/target"):
        bus = disk.get("bus")
        if bus in ("ide", "sata"):
            yield "disk-" + disk.get("dev", ""), bus, "disks", _(
                "Consider VirtIO for lower disk overhead. Install the guest driver before changing the boot disk.")
    for nic in root.findall("./devices/interface"):
        model = nic.find("model")
        mac = nic.find("mac")
        if model is not None and model.get("type") in ("e1000", "e1000e", "rtl8139", "ne2k_pci"):
            name = mac.get("address") if mac is not None else None
            if name:
                yield "nic-" + name, model.get("type"), "network", _(
                    "Consider a VirtIO adapter. Check guest drivers and network configuration first.")
    if root.find("./devices/channel/target[@name='org.qemu.guest_agent.0']") is None:
        yield "guest-agent", "—", "options", _("Enable the guest agent for better guest visibility.")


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


def pressure(samples):
    if len(samples) != 4 or not 0 <= time.time() - samples[-1][0] <= 900:
        return
    loads = []
    for (start, before, cores, _free), (end, after, count, _remaining) in zip(samples, samples[1:]):
        if not 240 <= end - start <= 720 or cores != count or after < before:
            return
        loads.append((after - before) / (end - start) / count / 1e7)
    if min(loads) >= 90:
        yield "CPU", "≥90%", "graphics", _("Sustained CPU load. Review the workload and vCPU allocation.")
    if all(row[3] is not None and row[3] < 10 for row in samples):
        yield "RAM", "<10%", "graphics", _("Low usable guest memory. Review memory allocation.")


@superuser_only
@require_GET
def tuning(request):
    return render(request, "tuning.html", {"clusters": cluster_groups(),
                                             "guests": Instance.objects.filter(is_template=False).select_related("compute").order_by("name")})


@superuser_only
@never_cache
@require_http_methods(["GET", "POST"])
def review(request, pk):
    vm = get_object_or_404(Instance, pk=pk, is_template=False)
    try:
        checks = list(findings(vm.inst_xml)) + list(pressure(vm.tuning_samples))
    except (libvirtError, etree.XMLSyntaxError):
        return HttpResponse(status=503)
    suggestions = []
    for key, value, tab, text in checks:
        signature = sha256(f"v1/{vm.uuid}/{key}/{value}".encode()).hexdigest()
        suggestions.append((key, value, tab, text, signature))
    if request.method == "POST":
        action = request.POST.get("action")
        if action not in ("ack", "restore"):
            return HttpResponse(status=400)
        match = next((row for row in suggestions if row[-1] == request.POST.get("signature")), None)
        if not match:
            return HttpResponse(status=409)
        key, value, tab, text, signature = match
        with audit_vm(request, vm, f"tuning {action} {key}"), transaction.atomic():
            vm = Instance.objects.select_for_update().get(pk=pk, uuid=vm.uuid)
            if action == "ack":
                vm.tuning_ack[key] = signature
            else:
                vm.tuning_ack.pop(key, None)
            vm.save(update_fields=["tuning_ack"])
    visible, muted = [], []
    for row in suggestions:
        (muted if vm.tuning_ack.get(row[0]) == row[-1] else visible).append(row)
    return render(request, "tuning_checks.html", {"vm": vm, "visible": visible, "muted": muted})
