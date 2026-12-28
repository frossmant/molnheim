"""The Health page's VM configuration and VM resources tabs: what the rules (rules.py) find. The fixes (fixes.py) are applied
from the VM's settings."""
import contextlib
from hashlib import sha256
import re

from django.contrib import messages
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods
from libvirt import libvirtError
from lxml import etree

from admin.decorators import superuser_only
from computes.models import Compute
from vrtManager import util
from vrtManager.connection import wvmConnect
from logs.audit import audit_vm
from molnheim.middleware import same_origin_referer
from operations.models import Operation
from . import rules, snooze
from .models import Instance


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


def host_software(host):
    """The QEMU a host runs VMs with: what a migration between two of them needs alike."""
    conn = wvmConnect(host.hostname, host.login, host.type)
    arch = util.get_xml_path(conn.get_cap_xml(), "/capabilities/host/cpu/arch")
    machines = [machine for machine in conn.get_all_machine_types(arch) if re.fullmatch(r"pc-q35-\d+\.\d+", machine)]
    return {"arch": arch, "emulator": conn.get_emulator(arch), "number": conn.wvm.getVersion(), "qemu": conn.get_version(),
            "libvirt": conn.get_lib_version(),
            "machine": max(machines, key=lambda name: [int(part) for part in name.rpartition("-")[2].split(".")], default="")}


@superuser_only
@require_GET
def host_qemu(request):
    """The hosts page's table of their QEMU, read from the hosts after the page loads."""
    from computes.inventory import scoped
    from computes.views import read_hosts

    hosts = sorted(scoped(request, list(Compute.objects.prefetch_related("tags"))), key=lambda h: (h.site_name, h.customer, h.cluster, h.name))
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
    return render(request, "host_qemu.html", {"hosts": hosts, "several": len({host.placement for host in hosts}) > 1})


@superuser_only
@require_GET
def tuning(request):
    tab = request.GET.get("tab")
    if tab == "hosts":  # where the forecast was before it had pages of its own
        return redirect("forecast")
    guests = Instance.objects.filter(is_template=False).select_related("compute").order_by("name")
    from computes.jobs import parallel_limit

    return render(request, "tuning.html", {"tab": "resources" if tab == "resources" else "configuration",
                                           "guests": guests, "batches": parallel_limit() > 0,
                                           "remediating": Operation.objects.filter(kind="instances.remediate", state__in=Operation.ACTIVE).exists()})


def acknowledge(pk, key):
    """Acknowledges the finding of that key on the VM, as its button does; False when the VM has it no more."""
    vm = Instance.objects.filter(pk=pk, is_template=False).first()
    if vm is None:
        return False
    try:
        match = next((finding for finding in rules.check(rules.Facts(vm), rules.active()) if finding.key == key), None)
    except (libvirtError, etree.XMLSyntaxError):
        return False
    if match is None:
        return False
    with transaction.atomic():
        vm = Instance.objects.select_for_update().get(pk=pk)
        vm.tuning_ack[key] = signature(vm, match.key, match.value)
        vm.open_findings = [row for row in vm.open_findings if row[0] != key]
        vm.save(update_fields=["tuning_ack", "open_findings"])
    return True


@superuser_only
@never_cache
@require_http_methods(["GET", "POST"])
def review(request, pk):
    vm = get_object_or_404(Instance, pk=pk, is_template=False)
    page = rules.RESOURCES if request.GET.get("tab") == "resources" else rules.CONFIGURATION
    try:
        found = rules.check(rules.Facts(vm), [rule for rule in rules.active() if rule.page == page])
    except (libvirtError, etree.XMLSyntaxError):
        return HttpResponse(status=503)
    for finding in found:
        object.__setattr__(finding, "signature", signature(vm, finding.key, finding.value))
    if request.method == "POST":
        action = request.POST.get("action")
        if action not in ("ack", "restore"):
            return HttpResponse(status=400)
        # a button outside the Health page: it goes back to where it was
        back = redirect(same_origin_referer(request, reverse("instances:instance", args=[pk]))) if "back" in request.POST else None
        match = next((finding for finding in found if finding.signature == request.POST.get("signature")), None)
        if not match:
            if back:
                messages.info(request, _("The status has already changed."))
            return back or HttpResponse(status=409)
        key = match.key
        with audit_vm(request, vm, f"tuning {action} {key}"), transaction.atomic():
            vm = Instance.objects.select_for_update().get(pk=pk, uuid=vm.uuid)
            snooze.Snooze.objects.filter(kind=snooze.FINDING, key=f"{vm.pk}:{key}").delete()
            if action == "ack":
                vm.tuning_ack[key] = match.signature
            else:
                vm.tuning_ack.pop(key, None)
            vm.save(update_fields=["tuning_ack"])
            if page == rules.RESOURCES:  # judged by the samples: the VM is not read
                vm.open_findings = [row for row in vm.open_findings if row[0] != key] + (
                    [rules.kept(match)] if action == "restore" and match.rule.on_vm else [])
                vm.save(update_fields=["open_findings"])
            else:
                with contextlib.suppress(libvirtError, etree.XMLSyntaxError):
                    vm.note_findings(vm.inst_xml)
        if back:
            messages.success(request, _("Acknowledged. It can be restored under Health, VM configuration."))
            return back
    visible, muted = [], []
    asleep = snooze.of_vm(vm)
    for finding in found:
        object.__setattr__(finding, "snoozed", asleep.get(finding.key))
        (muted if finding.signature in vm.tuning_ack.values() else visible).append(finding)
    visible.sort(key=lambda finding: finding.rule.level != "warning")
    return render(request, "tuning_checks.html", {
        "vm": vm, "visible": visible, "muted": muted, "fixable": not vm.compute.read_only, "one_by_one": rules.ONE_BY_ONE})
