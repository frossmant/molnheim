# Modified for Molnheim.
from admin.decorators import superuser_only
from django.contrib import messages
from django.shortcuts import render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST
from libvirt import VIR_DOMAIN_RUNNING, VIR_DOMAIN_SHUTOFF, VIR_DOMAIN_XML_INACTIVE, libvirtError
from logs.audit import audit_vm
from lxml import etree
from vrtManager import util
from vrtManager.nodedevs import (
    hostdev_problems,
    hostdev_users,
    managed_pci,
    node_devices,
    pci_problems,
    usb_unmatched,
)
from . import _back, get_instance, serialize_compute_mutation, serialize_instance_mutation


def _hostdevs_of(tree):
    """The host devices a definition gives its VM, and which PCI ones libvirt manages."""
    return (*hostdev_users([tree]), managed_pci(tree))


def _host_devices(instance):
    """The host's PCI and USB devices, each with why it cannot be given to
    the VM (pci_problems, hostdev_problems; none: it can). A USB device is
    named by its address when the host has more than one of its model, else
    by model; a PCI device is checked alone on a running VM, as it is
    hot-plugged, and with the managed PCI devices of the VM's next start on
    a shut-off one, as libvirt takes them from the host along with it."""
    pci, usb = node_devices(instance.proxy)
    own_pci = instance.proxy.get_hostdevs()[1]
    # libvirt takes a hot-plugged device alone from the host, and a group's managed devices as the VM starts
    if instance.proxy.instance.isActive():
        managed = set()
    else:
        managed = {row["address"] for row in own_pci if row["managed"] and row["next"]}
    by_address = {device["address"]: device for device in pci}
    # the problems in the page's language (vrtManager.nodedevs gives messages)
    def shown(problems):
        return [util.render(m["text"], m["values"], _) for m in problems]

    for device in pci:
        device["problems"] = shown(pci_problems(instance.name, device, by_address, managed | {device["address"]}))
        if device["address"] in {row["address"] for row in own_pci}:
            device["problems"].append(_("The VM has it"))
    for device in usb:
        address = (device["bus"], device["device"]) if device["same_model"] else None
        device["selector"] = (*device["model"], address)
        device["problems"] = shown(hostdev_problems(instance.name, pci, [device], set(), [device["selector"]]))
        if instance.name in device["vms"]:
            device["problems"].append(_("The VM has it"))
    return pci, usb


@superuser_only
def host_devices(request, pk):
    """The add forms of the Host devices tab, loaded when the tab opens:
    their choices scan every VM of the host."""
    instance = get_instance(request.user, pk)
    try:
        pci, usb = _host_devices(instance)
        domain = instance.proxy.instance
        state = domain.info()[0]
        # the VM's next start takes its USB devices as its definition names them
        unmatched = usb_unmatched([etree.fromstring(domain.XMLDesc(VIR_DOMAIN_XML_INACTIVE))], usb)
        saved = domain.hasManagedSaveImage(0)  # the VM would start from it without the change
        context = {"instance": instance, "host_pci": pci, "host_usb": usb, "running": state == VIR_DOMAIN_RUNNING,
                   "unmatched": [util.render(m["text"], m["values"], _) for m in unmatched], "usb_frozen": saved,
                   "pci_frozen": state not in (VIR_DOMAIN_RUNNING, VIR_DOMAIN_SHUTOFF) or saved}
    except libvirtError as err:
        context = {"instance": instance, "error": err}
    return render(request, "instances/host_devices_form.html", context)


@require_POST
@superuser_only
@serialize_compute_mutation
def add_usb_hostdev(request, pk):
    """Gives the VM a USB device of its host; checked under the compute's
    claim, so no other VM gets it meanwhile."""
    instance = get_instance(request.user, pk)
    chosen = request.POST.get("usb_device", "")
    # the address and the IDs: a device replugged meanwhile may have another's address
    device = next((d for d in _host_devices(instance)[1] if f"{d['bus']}/{d['device']}/{d['ids']}" == chosen), None)
    if device is None:
        messages.error(request, _("The host has no USB device %(device)s; reload the page") % {"device": chosen})
    elif device["problems"]:
        messages.error(request, "; ".join(device["problems"]))
    else:
        vendor, product, address = device["selector"]
        with audit_vm(request, instance, f"add USB device {device['ids']} ({device['product']})"):
            instance.proxy.add_usb_hostdev(vendor, product, address)
    return _back(request, pk, "hostdevs")


@require_POST
@superuser_only
@serialize_compute_mutation
def add_pci_hostdev(request, pk):
    """Gives the VM a PCI device of its host, hot-plugged while it runs;
    checked under the compute's claim, so no other VM gets it or its IOMMU
    group meanwhile."""
    instance = get_instance(request.user, pk)
    chosen = request.POST.get("pci_device", "")
    device = next((d for d in _host_devices(instance)[0] if d["address"] == chosen), None)
    if device is None:
        messages.error(request, _("The host has no PCI device %(device)s") % {"device": chosen})
    elif device["problems"]:
        messages.error(request, "; ".join(device["problems"]))
    else:
        with audit_vm(request, instance, f"add PCI device {device['address']} ({device['product']})"):
            instance.proxy.add_pci_hostdev(device["address"])
    return _back(request, pk, "hostdevs")


@require_POST
@superuser_only
@serialize_instance_mutation
def delete_pci_hostdev(request, pk):
    instance = get_instance(request.user, pk)
    address = request.POST.get("address", "")
    with audit_vm(request, instance, f"remove PCI device {address}") as entry:
        if instance.proxy.delete_pci_hostdev(address):
            entry.action = f"request the removal of PCI device {address}"
            messages.warning(request, _("Removal of PCI device %(address)s requested: the guest has not let it go yet; "
                                        "it stays in the running VM until it does or the VM stops.") % {"address": address})
    return _back(request, pk, "hostdevs")


@require_POST
@superuser_only
@serialize_instance_mutation
def delete_usb_hostdev(request, pk):
    instance = get_instance(request.user, pk)
    vendor, product = request.POST.get("vendor", ""), request.POST.get("product", "")
    bus, _sep, device = request.POST.get("address", "").partition("/")
    address = (int(bus), int(device)) if bus.isdigit() and device.isdigit() else None
    with audit_vm(request, instance, f"remove USB device {vendor[2:]}:{product[2:]}"):
        instance.proxy.delete_usb_hostdev((vendor, product, address))
    return _back(request, pk, "hostdevs")
