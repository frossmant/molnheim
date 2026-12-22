# Modified for Molnheim.
from ipaddress import ip_address
from accounts.models import UserInstance
from admin.decorators import superuser_only
from computes.models import Compute
from django.contrib import messages
from django.conf import settings
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from instances.models import Instance
from .. import addresses, report
from ..states import state_label


def _address_scope(user):
    """What the address search and the VM report read for the user: whether
    the user sees hosts, the registered VMs by (compute id, UUID), and the
    targets. Administrators read every compute, VMs the panel has not
    registered included; other users only their own VMs. A VM is its compute
    and UUID: one UUID may be defined on two hosts."""
    show_hosts = user.is_superuser or user.has_perm("instances.view_instances")
    if show_hosts:
        known = {(inst.compute_id, inst.uuid): inst for inst in Instance.objects.all()}
        return show_hosts, known, [addresses.Target(compute, None) for compute in Compute.objects.all()]
    known = {(inst.compute_id, inst.uuid): inst for inst in
             Instance.objects.filter(userinstance__user=user).select_related("compute")}
    scopes = {}
    for inst in known.values():
        scopes.setdefault(inst.compute_id, addresses.Target(inst.compute, set())).uuids.add(inst.uuid)
    return show_hosts, known, list(scopes.values())


def find_address(request):
    """
    The running VMs using an IP address or an address in a network, or the
    VMs with a NIC of a MAC address, shut-off ones too
    (instances/addresses.py), as JSON for the Instances page's dialog.
    Administrators search every compute, VMs the panel has not registered
    included, and see the hosts; other users only their own VMs, without
    hosts or host errors.
    """
    query = request.GET.get("q", "")
    mac = addresses.parse_mac(query)
    if mac is None:
        try:
            network = addresses.parse_query(query)
        except ValueError:
            return JsonResponse({"error": _("Enter an IP address, a network such as 192.0.2.0/24, or a MAC address.")},
                                status=400)
    show_hosts, known, targets = _address_scope(request.user)
    try:
        result = addresses.find_mac(targets, mac) if mac else addresses.find(targets, network)
    except addresses.Busy:
        return JsonResponse({"error": _("Too many searches are still running; try again shortly.")}, status=409)

    hosts = {target.compute.id: target.compute.name for target in targets}
    matches = []
    for match in result["matches"]:
        inst = known.get((match["compute_id"], match["uuid"]))
        if inst is None and not show_hosts:
            continue
        row = {key: match[key] for key in ("address", "mac", "sources", "conflict")}
        row.update(vm=inst.name if inst else match["name"], registered=inst is not None,
                   url=reverse("instances:instance", args=[inst.id]) + "#network" if inst else None)
        if show_hosts:
            row["host"] = hosts[match["compute_id"]]
        matches.append(row)
    coverage = {key: result[key] for key in ("checked", "no_agent", "unread")}
    if show_hosts:
        coverage.update(hosts_down=result["hosts_down"], hosts_unfinished=result["hosts_unfinished"])
    else:
        coverage["some_unchecked"] = bool(result["hosts_down"] or result["hosts_unfinished"])
    return JsonResponse({"matches": matches, "coverage": coverage, "read_at": timezone.now().isoformat()})


@superuser_only
def vm_report(request):
    """
    Every VM on every compute (shut-off ones and those the panel has not
    registered too), with its state, host, OS, size, addresses and owners,
    as an Excel workbook; a second sheet says what could not be read
    (instances/addresses.py inventory).
    """
    if not getattr(settings, "VM_REPORT_ENABLED", False):
        raise Http404
    known, targets = _address_scope(request.user)[1:]
    try:
        result = addresses.inventory(targets)
    except addresses.Busy:
        messages.error(request, _("Too many searches are still running; try again shortly."))
        return redirect("instances:index")

    hosts = {target.compute.id: target.compute.name for target in targets}
    owners = {}
    for owner in UserInstance.objects.select_related("user", "instance"):
        owners.setdefault((owner.instance.compute_id, owner.instance.uuid), []).append(owner.user.username)
    tags = {(vm.compute_id, vm.uuid): [tag.name for tag in vm.tags.all()] for vm in Instance.objects.prefetch_related("tags")}
    # in the reader's language
    header = [_("VM"), _("State"), _("Host"), _("OS"), _("OS family"), _("vCPUs"), _("Memory (MiB)"), _("IP addresses"),
              _("Address sources"), _("MAC addresses"), _("Owners"), _("Tags"), _("In the panel")]
    rows = []
    for vm in result["vms"]:
        key = (vm["compute_id"], vm["uuid"])
        # a link-local address (fe80::) is not one to report: every NIC has its own
        reported = [(address, sources) for address, sources in vm["addresses"]
                    if not ip_address(address).is_link_local]
        found = {source for _address, sources in reported for source in sources}
        rows.append([vm["name"], str(state_label(vm["state"])[0]), hosts[vm["compute_id"]], vm["os"], vm["os_family"],
                     vm["vcpus"], vm["memory"], ", ".join(address for address, _sources in reported),
                     ", ".join(s for s in addresses.SOURCES.values() if s in found), ", ".join(vm["macs"]),
                     ", ".join(sorted(owners.get(key, []))), ", ".join(tags.get(key, [])),
                     _("yes") if key in known else _("no")])

    notes = [_("Created: %(time)s") % {"time": f"{timezone.localtime():%Y-%m-%d %H:%M}"},
             _("VMs listed: %(n)s") % {"n": len(rows)},
             _("Running VMs read: %(n)s") % {"n": result["checked"]},
             _("Without a connected guest agent (a static address on them cannot be seen): %(n)s") % {"n": result["no_agent"]},
             _("Guest agents not read (a paused VM, no answer in time, or an error): %(n)s") % {"n": result["unread"]}]
    if result["hosts_down"]:
        notes.append(_("Hosts not reached: %(hosts)s") % {"hosts": ", ".join(result["hosts_down"])})
    if result["hosts_unfinished"]:
        notes.append(_("Hosts not finished in time: %(hosts)s") % {"hosts": ", ".join(result["hosts_unfinished"])})
    response = HttpResponse(report.workbook(_("VMs"), header, rows, _("Coverage"), notes),
                            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f'attachment; filename="vms-{timezone.localtime():%Y%m%d-%H%M}.xlsx"'
    return response
