# Modified for Molnheim.
from admin.decorators import superuser_only
from django.contrib import messages
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST
from libvirt import libvirtError
from logs.audit import audit_vm
from molnheim.middleware import same_origin_referer
from vrtManager import util
from vrtManager.interface import wvmInterface
from .. import utils
from . import _back, _is_int, get_instance, no_pci_slot, serialize_instance_mutation


@require_POST
@superuser_only
@serialize_instance_mutation
def change_network(request, pk):
    instance = get_instance(request.user, pk)
    back = same_origin_referer(request, reverse("instances:instance", args=[pk])) + "#network"

    # Each NIC has its own form; its fields end with that NIC's index.
    nums = [key[len("net-old-mac-"):] for key in request.POST if key.startswith("net-old-mac-")]
    if len(nums) != 1:
        messages.error(request, _("Select one network interface to change"))
        return redirect(back)
    num = nums[0]
    old_mac = request.POST[f"net-old-mac-{num}"]
    mac = request.POST.get(f"net-mac-{num}", "").strip() or old_mac
    try:
        util.validate_macaddr(mac)
    except ValueError as err:
        messages.error(request, err)
        return redirect(back)

    # the form keeps what it does not change: one shown before another change would undo it
    shown = next((net for net in instance.config_networks if net["mac"] == old_mac), None)
    if shown and request.POST.get(f"net-seen-{num}") != shown["seen"]:
        messages.error(request, _("Network interface %(mac)s was changed meanwhile; reload the page") % {"mac": old_mac})
        return redirect(back)

    # no source: the NIC keeps the one it has, which the host's lists may not show
    raw_source = request.POST.get(f"net-source-{num}", "")
    (source, source_type) = utils.get_network_tuple(raw_source) if raw_source else (None, None)
    try:
        with audit_vm(request, instance, f"change interface {old_mac}"):
            if source_type == "iface":
                iface = wvmInterface(
                    instance.compute.hostname,
                    instance.compute.login,
                    instance.compute.password,
                    instance.compute.type,
                    source,
                )
                source_type = iface.get_type()
            instance.proxy.change_network(
                old_mac,
                mac,
                source,
                source_type,
                request.POST.get(f"net-model-{num}"),
                request.POST.get(f"net-nwfilter-{num}", ""),
            )
    except libvirtError as err:
        messages.error(request, err)
        return redirect(back)

    if instance.proxy.get_status() != 5:
        messages.success(request, _("The network card is changed. The VM uses it after it is shut down and started again."))
    else:
        messages.success(request, _("Network device changed"))
    return redirect(back)


def add_network_action(request, pk, tab):
    instance = get_instance(request.user, pk)

    network = request.POST.get("add-net-network")
    if not network:
        messages.error(request, _("No network selected"))
        return _back(request, pk, tab)
    mac = request.POST.get("add-net-mac")
    # the form fills in a random MAC: a form sent twice would add a second NIC with it
    if mac and mac.lower() in {net["mac"].lower() for net in instance.networks + instance.config_networks}:
        messages.error(request, _("The VM already has a network device with MAC %(mac)s") % {"mac": mac})
        return _back(request, pk, tab)
    nwfilter = request.POST.get("add-net-nwfilter")
    (source, source_type) = utils.get_network_tuple(network)
    model = request.POST.get("add-net-model")

    try:
        with audit_vm(request, instance, f"add interface on {source}"):
            if source_type == "iface":
                iface = wvmInterface(
                    instance.compute.hostname,
                    instance.compute.login,
                    instance.compute.password,
                    instance.compute.type,
                    source,
                )
                source_type = iface.get_type()
            instance.proxy.add_network(mac, source, source_type, model=model, nwfilter=nwfilter)
    except libvirtError as err:
        if not no_pci_slot(request, err, _("The running VM has no free PCI slot for another network device: "
                                           "shut it down and start it again: it then has free ones.")):
            raise
    return _back(request, pk, tab)


@require_POST
@superuser_only
@serialize_instance_mutation
def add_network(request, pk):
    return add_network_action(request, pk, "network")


def delete_network_action(request, pk, tab):
    instance = get_instance(request.user, pk)
    mac_address = request.POST.get("delete_network", "")

    with audit_vm(request, instance, f"remove interface {mac_address}"):
        instance.proxy.delete_network(mac_address)
    return _back(request, pk, tab)


@require_POST
@superuser_only
@serialize_instance_mutation
def delete_network(request, pk):
    return delete_network_action(request, pk, "network")


@require_POST
@superuser_only
@serialize_instance_mutation
def set_link_state(request, pk):
    instance = get_instance(request.user, pk)

    mac_address = request.POST.get("mac", "")
    state = request.POST.get("set_link_state")
    state = "down" if state == "up" else "up"
    with audit_vm(request, instance, f"set link {state} on interface {mac_address}"):
        instance.proxy.set_link_state(mac_address, state)
    return _back(request, pk, "network")


@require_POST
@superuser_only
@serialize_instance_mutation
def set_qos(request, pk):
    instance = get_instance(request.user, pk)

    qos_dir = request.POST.get("qos_direction", "")
    average = request.POST.get("qos_average") or 0
    peak = request.POST.get("qos_peak") or 0
    burst = request.POST.get("qos_burst") or 0
    mac_key = [key for key in request.POST if "mac" in key]
    mac = request.POST.get(mac_key[0]) if mac_key else None
    if not mac or qos_dir not in ("inbound", "outbound"):
        messages.error(request, _("Select a network interface and a QoS direction"))
        return _back(request, pk, "network")
    if not all(_is_int(rate) for rate in (average, peak, burst)):
        messages.error(request, _("QoS rates must be whole numbers"))
        return _back(request, pk, "network")

    with audit_vm(request, instance, f"set {qos_dir} QoS on interface {mac}"):
        instance.proxy.set_qos(mac, qos_dir, average, peak, burst)
    if instance.proxy.get_status() == 5:
        messages.success(
            request, _("%(qos_dir)s QoS is set") % {"qos_dir": _(qos_dir.capitalize())}
        )
    else:
        messages.success(
            request,
            _("%(qos_dir)s QoS is set. A running VM gets it after it is powered off and on.")
            % {"qos_dir": _(qos_dir.capitalize())},
        )

    return _back(request, pk, "network")


@require_POST
@superuser_only
@serialize_instance_mutation
def unset_qos(request, pk):
    instance = get_instance(request.user, pk)
    qos_dir = request.POST.get("qos_direction", "")
    mac = request.POST.get("net-mac")
    if not mac or qos_dir not in ("inbound", "outbound"):
        messages.error(request, _("Select a network interface and a QoS direction"))
        return _back(request, pk, "network")
    with audit_vm(request, instance, f"remove {qos_dir} QoS from interface {mac}"):
        instance.proxy.unset_qos(mac, qos_dir)

    if instance.proxy.get_status() == 5:
        messages.success(
            request, _("%(qos_dir)s QoS is deleted") % {"qos_dir": _(qos_dir.capitalize())}
        )
    else:
        messages.success(
            request,
            _("%(qos_dir)s QoS is deleted. A running VM keeps the old limit until it is powered off and on.")
            % {"qos_dir": _(qos_dir.capitalize())},
        )
    return _back(request, pk, "network")
