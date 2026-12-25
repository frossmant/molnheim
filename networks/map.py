"""The network map of a cluster: which physical ports of its hosts carry which networks and VLANs, and which VMs are on them."""
from concurrent.futures import ThreadPoolExecutor

from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from libvirt import libvirtError
from lxml import etree

from admin.decorators import superuser_only
from computes import inventory
from computes.models import Cluster, Compute
from instances.models import Instance, SavedConfig
from vrtManager.interface import wvmInterfaces
from vrtManager.network import wvmNetworks

from .views import MODES


def read(host):
    """(networks, interfaces) of the host, None for what it does not tell."""
    where = host.hostname, host.login, host.password, host.type
    try:
        nets = wvmNetworks(*where).get_networks_info()
    except (libvirtError, ValueError):
        return None, None
    try:
        return nets, wvmInterfaces(*where).get_ifaces_info()
    except (libvirtError, ValueError):
        return nets, None


def uplinks(device, ifaces):
    """The physical devices beneath a bridge, bond or VLAN: [(name, link)], none when the host does not tell."""
    by_name, found, seen, look = {iface["name"]: iface for iface in ifaces or ()}, {}, set(), [(device, None)]
    while look:
        name, link = look.pop()
        if name in seen or not name:
            continue
        seen.add(name)
        members = by_name.get(name, {}).get("members") or []
        for member in members:
            if not (member["name"] or "").startswith(("vnet", "macvtap", "tap")):
                look.append((member["name"], member["link"]))
        if name != device and not members or name == device and not members and by_name.get(name, {}).get("type") == "ethernet":
            found[name] = link or by_name.get(name, {}).get("link")
    return sorted(found.items())


def cards(xml):
    """[(kind, source, port group, VLAN)] of a VM's network cards; kind: network, bridge or direct."""
    found = []
    for card in etree.fromstring(xml).findall("devices/interface"):
        source, kind = card.find("source"), card.get("type")
        if source is None or kind not in ("network", "bridge", "direct"):
            continue
        tags = "+".join(tag.get("id", "") for tag in card.findall("vlan/tag"))
        found.append((kind, source.get({"network": "network", "bridge": "bridge", "direct": "dev"}[kind]) or "", source.get("portgroup") or "", tags))
    return found


def drawn(hosts, reports, vms):
    """{nodes, links} of the map. A network is one node for all the hosts that have it under one name."""
    nodes, links = {}, set()

    def node(key, column, name, **more):
        nodes.setdefault(key, {"id": key, "column": column, "name": name, **more})
        return key

    nets, by_bridge = {}, {}
    for host, (found, ifaces) in zip(hosts, reports):
        for net in found or ():
            key = node(f"net:{net['name']}", 1, net["name"], note=str(MODES.get(net["mode"], (net["mode"],))[0]) + (f" · {net['device']}" if net["device"] else ""),
                       url=reverse("network", args=[host.pk, net["name"]]), off=not net["status"])
            nodes[key]["off"] = nodes[key]["off"] and not net["status"]
            nets[(host.pk, net["name"])] = net
            if net["device"]:
                by_bridge[(host.pk, net["device"])] = key
            _lines(node, links, host, net["device"], ifaces, key)
    for vm, xml in vms:
        host = next(host for host in hosts if host.pk == vm.compute_id)
        ifaces = reports[hosts.index(host)][1]
        right = node(f"vm:{vm.pk}", 3, vm.name, note=host.name, url=reverse("instances:instance", args=[vm.pk]) + "#network", off=not vm.running_id)
        for kind, source, group, tags in cards(xml):
            net = nets.get((host.pk, source)) if kind == "network" else None
            if kind == "network":
                key = node(f"net:{source}", 1, source, note=_("Missing on a host") if reports[hosts.index(host)][0] is not None and net is None else "", url="", off=False)
            else:
                key = by_bridge.get((host.pk, source)) or node(f"dev:{source}", 1, source, note=_("Bridge") if kind == "bridge" else _("Macvtap"), url="", off=False)
                if key.startswith("dev:"):
                    _lines(node, links, host, source, ifaces, key)
            if not tags and net:
                profile = net["profile"]
                chosen = next((row for row in profile["portgroups"] if row[0] == group), None) if group else next((row for row in profile["portgroups"] if row[1] == "yes"), None)
                tags = "+".join(number for number, _native in (chosen[2][1] if chosen and chosen[2][1] else profile["vlan"][1]))
            if tags or group:
                middle = node(f"vlan:{key}:{group}:{tags}", 2, f"VLAN {tags}" if tags else group, note=group if tags else "", url="", off=False)
                links |= {(key, middle), (middle, right)}
            else:
                links.add((key, right))
    return {"nodes": sorted(nodes.values(), key=lambda row: (row["column"], row["name"].casefold())), "links": sorted(links)}


def _lines(node, links, host, device, ifaces, key):
    for name, link in uplinks(device, ifaces):
        links.add((node(f"port:{host.pk}:{name}", 0, f"{host.name} · {name}", note="", url=reverse("interfaces", args=[host.pk]), off=link == "down"), key))


@never_cache
@superuser_only
@require_GET
def network_map(request):
    fleet = list(Compute.objects.prefetch_related("tags").order_by("name"))
    navigation = inventory.tree(request, fleet)
    cluster = get_object_or_404(Cluster, pk=navigation.get("active_cluster") or 0)
    hosts = [host for host in fleet if cluster.contains(host)]
    with ThreadPoolExecutor(max_workers=6) as workers:
        reports = list(workers.map(read, hosts))
    newest = {}
    vms = {vm.pk: vm for vm in Instance.objects.filter(compute__in=hosts, is_template=False).order_by("name")}
    for pk, xml in SavedConfig.objects.filter(instance__in=vms).order_by("pk").values_list("instance", "xml").iterator():
        newest[pk] = xml
    return render(request, "network_map.html", {
        **navigation, "map": drawn(hosts, reports, [(vm, newest[pk]) for pk, vm in vms.items() if pk in newest]),
        "columns": [_("Ports of the hosts"), _("Networks"), _("VLANs"), _("Virtual machines")],
        "offline": [host for host, report in zip(hosts, reports) if report[0] is None],
        "untold": [host for host, report in zip(hosts, reports) if report[0] is not None and report[1] is None]})
