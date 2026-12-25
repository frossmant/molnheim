"""The room that high availability keeps: whichever host of the cluster is lost, the VMs that run on it fit on the others. What would end that is
refused, a VM's start or its move, and so is the policy where it cannot be kept. A VM that is to stay on its host needs no room elsewhere, but takes its
own. While a host is away or in maintenance the room is in use, and nothing is refused."""
import time
from itertools import combinations

from django.db import transaction
from django.utils.translation import gettext_noop
from libvirt import VIR_CONNECT_LIST_DOMAINS_ACTIVE, VIR_DOMAIN_XML_INACTIVE, libvirtError
from lxml import etree

from vrtManager import util

from .failover import Where
from .models import Cluster, Compute

OWN = 1 << 20  # KiB of memory left to a host


def memory(xml):
    """KiB the VM starts with, the most it may take."""
    node = etree.fromstring(xml).find("memory")
    return 0 if node is None else int(node.text) // {"b": 1024, "bytes": 1024}.get(node.get("unit", "KiB"), 1) * {"MiB": 1024, "GiB": 1048576}.get(node.get("unit"), 1)


def read(hosts):
    """({host: its memory}, {host: {uuid: memory of a VM that is on}}), in KiB; None when a host does not answer."""
    sizes, guests = {}, {}
    try:
        for host in hosts:
            if host.status is not True:
                return None
            sizes[host.pk] = int(host.connection.getInfo()[1]) << 10
            guests[host.pk] = {dom.UUIDString(): dom.info()[1] for dom in host.connection.listAllDomains(VIR_CONNECT_LIST_DOMAINS_ACTIVE)}
    except libvirtError:
        return None
    return sizes, guests


def staying(hosts):
    """The uuids of their VMs that are not started elsewhere."""
    from . import focus

    return set(focus.staying(hosts).values_list("uuid", flat=True))


def fit(needs, rooms):
    """Whether VMs fit: needs: [(memory, the hosts it may go to)], rooms: {host: memory}. The largest first, or those with the fewest hosts, each tried
    both where the most and where the least is left. It may miss a way that only trying every one would find, and then says no."""
    for order in (lambda need: -need[0], lambda need: (len(need[1]), -need[0])):
        for pick in (max, min):
            left = dict(rooms)
            for need, hosts in sorted(needs, key=order):
                best = pick((pk for pk in hosts if left.get(pk, -1) >= need), key=lambda pk: (left[pk], pk), default=None)
                if best is None:
                    break
                left[best] -= need
            else:
                return True
    return False


class Rules:
    """What says where the VMs of these hosts may start again: which stay, the hosts chosen for single ones, the cluster's groups and the placement rules."""

    def __init__(self, hosts, failover=None, tolerate=None):
        from instances.models import Instance

        from .models import ApartRule

        self.stay = staying(hosts)
        cluster = Cluster.of(hosts[0]) if hosts else None
        self.tolerate = tolerate or (cluster.tolerate if cluster else 1)
        self.where = Where(hosts, failover)
        self.own = {uuid: pk for uuid, pk in Instance.objects.filter(compute__in=hosts, failover_host__in=hosts).values_list("uuid", "failover_host")}
        self.only, self.together = {}, []
        known = set(Instance.objects.filter(compute__in=hosts).values_list("uuid", flat=True))
        for rule in ApartRule.objects.filter(kind__in=(*ApartRule.MUST, ApartRule.TOGETHER), instances__compute__in=hosts).distinct().prefetch_related("instances", "hosts"):
            uuids = {vm.uuid for vm in rule.instances.all()} & known
            if rule.kind == ApartRule.TOGETHER:
                self.together.append(uuids)
                continue
            allowed = {host.pk for host in hosts if rule.allows(host)}
            for uuid in uuids:
                self.only[uuid] = self.only.get(uuid, allowed) & allowed

    def hosts(self, uuid, pk):
        """Those it may start on, of those its rules allow."""
        near = {self.own[uuid]} if self.own.get(uuid, pk) != pk else self.where.near[pk]
        return near & self.only.get(uuid, near)

    def bound(self, uuid, pk, lost=()):
        chosen = self.own.get(uuid, pk)
        return uuid in self.only and not (self.only[uuid] - {pk, *lost}) or chosen != pk and (chosen in lost or not self.hosts(uuid, pk))

    def needs(self, pk, guests, lost=()):
        """[(memory, the hosts it may go to)] of a host's VMs; those that belong together are one. One that a rule keeps on this host, or on those lost
        with it, is as one that stays."""
        rows = {uuid: (need, self.hosts(uuid, pk) - set(lost)) for uuid, need in guests.items() if uuid not in self.stay and not self.bound(uuid, pk, lost)}
        for team in self.together:
            here = sorted(team & rows.keys())
            for uuid in here[1:]:
                need, hosts = rows.pop(uuid)
                rows[here[0]] = rows[here[0]][0] + need, rows[here[0]][1] & hosts
        return list(rows.values())


def short(sizes, guests, rules):
    """The hosts whose VMs do not all fit on the others, when as many are lost at once as the cluster is to
    bear, or a whole side of a redundancy group."""
    left, found = {pk: size - OWN - sum(guests[pk].values()) for pk, size in sizes.items()}, set()
    for lost in [*combinations(sizes, min(rules.tolerate, max(len(sizes) - 1, 1))), *(side for side in rules.where.sides if set(side) <= sizes.keys())]:
        if not set(lost) <= found and not fit([need for pk in lost for need in rules.needs(pk, guests[pk], lost)], left):
            found |= set(lost)
    return [pk for pk in sizes if pk in found]


def lacking(hosts, **asked):
    """Those of the hosts whose VMs do not all fit on the others; None when one does not answer."""
    found = read(hosts)
    if found is None:
        return None
    pks = short(*found, Rules(hosts, **asked))
    return [host for host in hosts if host.pk in pks]


def kept(host):
    """The hosts of its cluster when that has room to keep now, else none."""
    cluster = Cluster.of(host)
    if cluster is None or cluster.goal != Cluster.ALL:
        return []
    hosts = [other for other in Compute.objects.filter(cluster=cluster.name).order_by("name") if cluster.contains(other)]
    return [] if len(hosts) < 2 or any(other.maintenance or other.read_only or other.off_since for other in hosts) else hosts


PROMISED = 120  # seconds that the room of a VM about to start counts before it runs


def promised(guests, reserved, uuid, now):
    """Adds the VMs that were let through a moment ago, and are not there yet, to the guests; the promises that still hold."""
    held = {}
    for other, row in reserved.items():
        if row["until"] < now or row["host"] not in guests or guests[row["host"]].get(other, 0) >= row["need"]:
            continue
        held[other] = row
        if other != uuid:
            for there in guests.values():
                there.pop(other, None)
            guests[row["host"]][other] = row["need"]
    return held


@transaction.atomic
def refuse(host, uuid, need):
    """Refuses the VM on the host with that memory (KiB) when a host's VMs would then not fit on the others. One at a time in a cluster: what is let
    through counts for the next, though it does not run yet."""
    if not kept(host):
        return
    cluster = Cluster.objects.select_for_update().get(pk=Cluster.of(host).pk)
    hosts = kept(host)
    found = read(hosts) if hosts else None
    if found is None or found[1][host.pk].get(uuid, 0) >= need:
        return
    sizes, guests = found
    now = time.time()
    held = promised(guests, cluster.reserved, uuid, now)
    rules = Rules(hosts)
    comes_from = next((pk for pk, there in guests.items() if uuid in there and pk != host.pk), None)
    kept_before = comes_from is None or not short(sizes, guests, rules)
    if comes_from is not None:
        guests[comes_from].pop(uuid)
    guests[host.pk][uuid] = need
    # a move within a cluster that did not keep the room before may be the way out
    if kept_before and (pks := short(sizes, guests, rules)):
        raise util.OperationError(gettext_noop(
            "The cluster is for high availability. With this VM on %(host)s, the VMs of %(names)s would not all fit on the other hosts if it was lost. "
            "Shut other VMs down, add memory or a host, or choose for less important VMs that they stay on their host."),
            host=host.name, names=", ".join(other.name for other in hosts if other.pk in pks))
    if uuid:
        held[uuid] = {"host": host.pk, "need": need, "until": now + PROMISED}
        Cluster.objects.filter(pk=cluster.pk).update(reserved=held)


def refuse_start(host, dom):
    from . import apart
    from .models import ApartRule

    if ApartRule.objects.filter(kind__in=ApartRule.MUST).exists():
        apart.refuse(dom.UUIDString(), host)
    if kept(host):
        refuse(host, dom.UUIDString(), memory(dom.XMLDesc(VIR_DOMAIN_XML_INACTIVE)))


def refuse_new(host, mib):
    """Refuses a VM made on the host, as if it was started: one that could not start needs no disks."""
    refuse(host, "", int(mib) << 10)


def refuse_move(instance, target):
    from . import apart

    apart.refuse(instance.pk, target)
    dom = instance.proxy.instance
    if dom.isActive():
        refuse(target, instance.uuid, dom.info()[1])
