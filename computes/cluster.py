"""Read-only, destination-specific storage checks for a placement group."""
from collections import defaultdict

from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from libvirt import VIR_DOMAIN_XML_INACTIVE, libvirtError
from xml.etree.ElementTree import ParseError

from admin.decorators import superuser_only
from vrtManager.instance import wvmInstances
from vrtManager.util import OperationError
from .models import Compute


def groups(hosts=None):
    if hosts is None:
        hosts = Compute.objects.exclude(cluster="").prefetch_related("tags").order_by("name")
    grouped = defaultdict(list)
    for host in hosts:
        if host.cluster:
            grouped[(host.site_name, host.customer, host.cluster)].append(host)
    return [members for members in grouped.values() if len(members) > 1]


def inspect_cluster(members):
    """Check both active and next-start definitions. Never create probe files or refresh shared pools."""
    active, connections, definitions = {}, {}, []
    pools = set()
    for host in members:
        try:
            conn = wvmInstances(host.hostname, host.login, host.password, host.type)
        except (libvirtError, OperationError):
            continue  # it is down or busy, which the lists of hosts tell: its storage is not known to be missing
        try:
            available = set(conn.get_storages(only_actives=True))
            pools.update(conn.wvm.listDefinedStoragePools())
            pools.update(available)
            active[host.pk] = available
            connections[host.pk] = conn
            for domain in conn.wvm.listAllDomains(0):
                name = domain.name()
                try:
                    working = domain.UUIDString() in host.busy_vms and domain.isPersistent()  # its live one could wait as long as its job
                    xml = [domain.XMLDesc(VIR_DOMAIN_XML_INACTIVE if working else 0)]
                    if not working and domain.isActive() and domain.isPersistent():
                        xml.append(domain.XMLDesc(VIR_DOMAIN_XML_INACTIVE))
                    definitions.append((host, name, xml))
                except libvirtError:
                    yield host, name, _("Unavailable")
        except libvirtError:
            yield host, _("Cluster storage"), _("Unavailable")

    for host in members:
        if host.pk not in connections:
            continue
        for pool in sorted(pools - active[host.pk]):
            yield host, _("Storage pool"), pool
        for origin, name, xml in definitions:
            try:
                for dev, label in connections[host.pk].missing_disks(xml, refresh=False, local=origin.pk == host.pk):
                    yield host, f"{origin.name} / {name} · {dev}", label if isinstance(label, str) else _("Unavailable")
            except (libvirtError, ParseError):
                yield host, f"{origin.name} / {name}", _("Unavailable")


@superuser_only
@require_GET
@never_cache
def storage(request, pk):
    host = get_object_or_404(Compute, pk=pk)
    members = next((group for group in groups() if host in group), [])
    return render(request, "cluster_result.html", {"host": host, "warnings": list(inspect_cluster(members))})
