"""The room that a redundancy group keeps when it is to: whichever host or side of it is lost, its redundant VMs that run there fit on the others. Groups on the same
hosts keep it together: the VMs of all of them fit at once. A group that keeps none has no part in it: its VMs start where something is left. What would end that is refused, a VM that is made, its start or its move, and so is the group where it cannot be kept. A redundant VM has its room also while it is off:
nothing else may take that. One that is not redundant needs no room elsewhere, but takes its own while it runs. While a host is away or in maintenance the room is in use, and nothing is refused."""
import time
from contextlib import contextmanager

from django.db import transaction
from django.db.models import OuterRef, Subquery
from django.utils.translation import gettext_noop
from libvirt import VIR_CONNECT_LIST_DOMAINS_ACTIVE, VIR_DOMAIN_XML_INACTIVE, libvirtError
from lxml import etree

from vrtManager import util

from .failover import Where, everyone, groups_of, hosts_in, key
from .models import Cluster, Compute

OWN = 1 << 20  # KiB of memory left to a host, unless its cluster says more (own)


def own(cluster):
    """KiB of memory left to each host of the cluster."""
    return cluster.account["own"] << 20 if cluster else OWN


def memory(xml):
    """KiB the VM starts with, the most it may take."""
    node = etree.fromstring(xml).find("memory")
    return 0 if node is None else int(node.text) // {"b": 1024, "bytes": 1024}.get(node.get("unit", "KiB"), 1) * {"MiB": 1024, "GiB": 1048576}.get(node.get("unit"), 1)


def read(hosts):
    """({host: its memory}, {host: {uuid: memory of a VM that takes it}}), in KiB; None when a host does not answer. Those that are on take it, and those that are off
    where the resource pool of the cluster counts all."""
    from . import pool

    found, cluster = running(hosts), Cluster.of(hosts[0]) if hosts else None
    if found and cluster and cluster.account["mode"] == pool.ALL:
        for pk, row in pool.load(hosts).items():
            found[1][pk] = {uuid: size[0] for uuid, size in row["off"].items() if uuid not in found[1][pk]} | found[1][pk]
    return found


def running(hosts):
    """The same of the VMs that are on."""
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


def resting(hosts):
    """The uuids of their VMs that are not started elsewhere."""
    from instances.models import Instance

    from . import focus

    return set(Instance.objects.filter(compute__in=hosts).exclude(pk__in=focus.restarted(hosts).values("pk")).values_list("uuid", flat=True))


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
    """What says where the VMs of these hosts may start again: which do not, the hosts chosen for single ones, their redundancy group and the
    placement rules. hosts: those of one cluster; groups: the keys of the redundancy groups whose VMs count, else those that keep room."""

    def __init__(self, hosts, groups=None):
        from instances.models import Instance

        from . import focus
        from .models import ApartRule

        self.cluster = cluster = Cluster.of(hosts[0]) if hosts else None
        self.groups = {key(group) for group in cluster.redundancy if (group.get("room") if groups is None else key(group) in groups)} if cluster else set()
        # {host: the group that a VM is in which the panel does not know yet}
        self.open = {host.pk: key(group) for host in hosts if (group := everyone(groups_of(cluster, host.pk))) and key(group) in self.groups}
        self.where, self.keep = Where(hosts, cluster), own(cluster) if hosts else OWN
        self.sides = [side for group, sides in self.where.sides.items() if group in self.groups for side in sides]
        rows = list(Instance.objects.filter(compute__in=hosts).values_list("pk", "uuid", "failover_host"))
        said, self.pks = focus.answers(hosts, cluster), [host.pk for host in hosts]
        self.own = {uuid: host for _pk, uuid, host in rows if host in self.pks}
        self.home = {uuid: said[pk].group for pk, uuid, _host in rows if pk in said and said[pk].group in self.groups}  # {uuid: its group}, of those that count
        self.only, self.together, self.sizes = {}, [], {}
        self.known = known = {uuid for _pk, uuid, _host in rows}  # and what they do: any other is as open says
        for rule in ApartRule.objects.filter(kind__in=(*ApartRule.MUST, ApartRule.TOGETHER), instances__compute__in=hosts).distinct().prefetch_related("instances", "hosts"):
            uuids = {vm.uuid for vm in rule.instances.all()} & known
            if rule.kind == ApartRule.TOGETHER:
                self.together.append(uuids)
                continue
            allowed = {host.pk for host in hosts if rule.allows(host)}
            for uuid in uuids:
                self.only[uuid] = self.only.get(uuid, allowed) & allowed

    def put(self, uuids, group):
        """These VMs, new ones or not, are in the group of that key, or in none that counts."""
        for uuid in uuids:
            self.known.add(uuid)
            self.home.pop(uuid, None)
            if group and group in self.groups:
                self.home[uuid] = group

    def group(self, uuid, pk):
        """The key of the group in which the VM on the host is, if that counts, else None."""
        return self.home.get(uuid) or (None if uuid in self.known else self.open.get(pk))

    def redundant(self, uuid, pk):
        return self.group(uuid, pk) is not None

    def held(self, guests):
        """The guests with the redundant VMs that are off, as their settings say."""
        from instances.models import Instance, SavedConfig

        there = {uuid for part in guests.values() for uuid in part}
        if away := self.home.keys() - there - self.sizes.keys():
            newest = SavedConfig.objects.filter(instance=OuterRef("pk")).values("xml")[:1]
            rows = Instance.objects.filter(compute__in=self.pks, uuid__in=away, is_template=False).annotate(saved=Subquery(newest)).values_list("uuid", "compute", "saved")
            self.sizes |= dict.fromkeys(away) | {uuid: (pk, memory(xml)) for uuid, pk, xml in rows if xml}
        full = {pk: dict(part) for pk, part in guests.items()}
        for uuid, row in self.sizes.items():
            if row and uuid not in there and uuid in self.home and row[0] in full:
                full[row[0]][uuid] = row[1]
        return full

    def hosts(self, uuid, pk):
        """Those it may start on, of those its rules allow."""
        near = {self.own[uuid]} if self.own.get(uuid, pk) != pk else self.where.near.get((self.group(uuid, pk), pk), set())
        return near & self.only.get(uuid, near)

    def bound(self, uuid, pk, lost=()):
        chosen = self.own.get(uuid, pk)
        return uuid in self.only and not (self.only[uuid] - {pk, *lost}) or chosen != pk and (chosen in lost or not self.hosts(uuid, pk))

    def needs(self, pk, guests, lost=()):
        """[(memory, the hosts it may go to)] of a host's VMs; those that belong together are one. One that a rule keeps on this host, or on those lost
        with it, is as one that stays."""
        rows = {uuid: (need, self.hosts(uuid, pk) - set(lost)) for uuid, need in guests.items() if self.redundant(uuid, pk) and not self.bound(uuid, pk, lost)}
        for team in self.together:
            here = sorted(team & rows.keys())
            for uuid in here[1:]:
                need, hosts = rows.pop(uuid)
                rows[here[0]] = rows[here[0]][0] + need, rows[here[0]][1] & hosts
        return list(rows.values())


def short(sizes, guests, rules):
    """The hosts whose redundant VMs do not all fit on the others, when one is lost or a whole side, or not even where they are."""
    guests = rules.held(guests)
    left = {pk: size - rules.keep - sum(guests[pk].values()) for pk, size in sizes.items()}
    found = {pk for pk in sizes if left[pk] < 0 and any(rules.redundant(uuid, pk) for uuid in guests[pk])}
    for lost in [*((pk,) for pk in sizes), *(side for side in rules.sides if set(side) <= sizes.keys())]:
        if not set(lost) <= found and not fit([need for pk in lost for need in rules.needs(pk, guests[pk], lost)], left):
            found |= set(lost)
    return [pk for pk in sizes if pk in found]


def _new(sizes, guests, rules, pk, need, group, count=1):
    """Whether the redundant VMs still all fit when so many new VMs of that memory (KiB) are on the host, in the group of that key or in none."""
    names = [f"new-{group}-{number}" for number in range(count)]
    rules.put(names, group)
    return not short(sizes, {**guests, pk: {**guests[pk], **dict.fromkeys(names, need)}}, rules)


def largest(found, rules, pk, group=None):
    """The KiB that one new VM on the host, in the group of that key or in none, may take at most, whole MiB."""
    sizes, guests = found
    low, high = 0, max(0, sizes[pk] - rules.keep - sum(guests[pk].values())) >> 10
    while low < high:
        half = (low + high + 1) // 2
        low, high = (half, high) if _new(sizes, guests, rules, pk, half << 10, group) else (low, half - 1)
    return low << 10


def more(found, rules, pks, need, group, most=99):
    """How many more VMs of that memory (KiB) in the group the hosts pks take, each put where the most is left."""
    sizes, guests = found[0], {pk: dict(part) for pk, part in found[1].items()}
    for count in range(most):
        full = rules.held(guests)
        for pk in sorted(pks, key=lambda pk: sum(full[pk].values()) - sizes[pk]):
            if _new(sizes, guests, rules, pk, need, group):
                rules.put([name := f"more-{count}"], group)
                guests[pk][name] = need
                break
        else:
            return count
    return most


def lacking(hosts, found=None, groups=None):
    """Those of the hosts whose VMs do not all fit on the others; None when one does not answer. found: what read gave; groups: as Rules has them."""
    found = found or read(hosts)
    if found is None:
        return None
    pks = [host.pk for host in hosts]
    short_of = short(*({pk: part[pk] for pk in pks} for part in found), Rules(hosts, groups))
    return [host for host in hosts if host.pk in short_of]


def teams(cluster, also=()):
    """[(hosts, the keys of the groups)]: the groups that keep room, and those of the keys also, with the hosts that they have between them. What one keeps on a host
    is no room for another."""
    found = []
    for group in cluster.redundancy if cluster else ():
        if group.get("room") or key(group) in also:
            pks, keys = set(hosts_in(group)), {key(group)}
            for team in [team for team in found if team[0] & pks]:
                found.remove(team)
                pks, keys = pks | team[0], keys | team[1]
            found.append((pks, keys))
    return found


def rooms(cluster, hosts):
    """[the hosts, of these, on which room is kept together]"""
    return [mine for pks, _keys in teams(cluster) if (mine := [host for host in hosts if host.pk in pks])]


def tight(cluster, hosts, found=None):
    """The hosts whose group is to keep room and does not with these hosts alone; None when one does not answer."""
    rows = [lacking(mine, found) for mine in rooms(cluster, hosts)]
    return None if None in rows else [host for row in rows for host in row]


def kept(host):
    """The hosts that keep room together with it now, or none: it is in no redundancy group that does, or one of them is away and the room in use."""
    pks = next((pks for pks, _keys in teams(Cluster.of(host)) if host.pk in pks), None)
    if not pks:
        return []
    hosts = list(Compute.objects.filter(pk__in=pks).order_by("name"))
    return [] if len(hosts) < 2 or any(other.maintenance or other.read_only or other.off_since for other in hosts) else hosts


PROMISED = 120  # seconds that the room of a VM about to start counts before it runs


def promised(guests, reserved, uuid, now):
    """Adds the VMs that were let through a moment ago, and are not there yet, to the guests; the promises that still hold, those of other groups too."""
    held = {}
    for other, row in reserved.items():
        if row["until"] >= now and row["host"] not in guests:
            held[other] = row
            continue
        if row["until"] < now or guests[row["host"]].get(other, 0) >= row["need"]:
            continue
        held[other] = row
        if other != uuid:
            for there in guests.values():
                there.pop(other, None)
            guests[row["host"]][other] = row["need"]
    return held


@transaction.atomic
def refuse(host, uuid, need, redundant=None, cpus=0, leaving=False):
    """redundant: whether the VM is to be so: "yes" or the key of its group, "no"; None: as the panel has it, or as the group does with a new one. Refuses the VM on the host with that memory (KiB) when a host's VMs would then not fit on the others. One at a time in a cluster: what is let
    through counts for the next, though it does not run yet."""
    from . import focus, pool

    pool.refuse(host, uuid, need, cpus, leaving)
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
    if redundant not in (None, ""):
        rules.put([uuid], focus.picked(cluster, host.pk, redundant))
    for vm in pool.coming():  # asked for a moment ago, and not there yet
        if vm["compute"] not in guests or vm["uuid"] in rules.known:
            continue
        if vm["redundant"]:
            rules.put([vm["uuid"]], focus.picked(cluster, vm["compute"], vm["redundant"]))
        if rules.redundant(vm["uuid"], vm["compute"]):
            guests[vm["compute"]].setdefault(vm["uuid"], vm["size"][0])
    comes_from = next((pk for pk, there in guests.items() if uuid in there and pk != host.pk), None)
    kept_before = comes_from is None or not short(sizes, guests, rules)
    if comes_from is not None:
        guests[comes_from].pop(uuid)
    guests[host.pk][uuid] = need
    # a move within a cluster that did not keep the room before may be the way out
    if kept_before and (pks := short(sizes, guests, rules)):
        raise util.OperationError(gettext_noop(
            "The redundancy group keeps room for its VMs, also for those that are off. With this VM on %(host)s, there would be too little for those of %(names)s. "
            "Give the VM less memory, shut down VMs that are not in the group, add memory or a host, or take less important VMs out of the group."),
            host=host.name, names=", ".join(other.name for other in hosts if other.pk in pks))
    if uuid:
        held[uuid] = {"host": host.pk, "need": need, "until": now + PROMISED}
        Cluster.objects.filter(pk=cluster.pk).update(reserved=held)


def takes(host, uuid, need):
    """Whether the VM may start on the host after a crash: one in a group that keeps room always, another only where that takes nothing of what is kept."""
    hosts = kept(host)
    found = read(hosts) if hosts else None
    if found is None:
        return True
    rules = Rules(hosts)
    if uuid in rules.home:
        return True
    guests = {pk: {other: size for other, size in part.items() if other != uuid} for pk, part in found[1].items()}
    if short(found[0], guests, rules):
        return True
    guests[host.pk][uuid] = need
    rules.put([uuid], None)
    return not short(found[0], guests, rules)


def strict(host):
    """Whether the resource pool of its cluster refuses what it does not have."""
    from .pool import TELL

    cluster = Cluster.of(host)
    return bool(cluster) and cluster.account["mode"] != TELL


def refuse_start(host, dom):
    from . import apart
    from .models import ApartRule

    if ApartRule.objects.filter(kind__in=ApartRule.MUST).exists():
        apart.refuse(dom.UUIDString(), host)
    if strict(host) or kept(host):
        xml = dom.XMLDesc(VIR_DOMAIN_XML_INACTIVE)
        refuse(host, dom.UUIDString(), memory(xml), cpus=int(etree.fromstring(xml).findtext("vcpu") or 0))


def refuse_new(host, mib, redundant=None, cpus=0, group=""):
    """Refuses a VM made on the host, as if it was started: one that could not start needs no disks."""
    from . import pool

    pool.refuse_share(Cluster.of(host), group, "", int(mib) << 10, int(cpus or 0))
    refuse(host, "", int(mib) << 10, redundant, int(cpus or 0))


def refuse_grow(instance, mib):
    """Refuses more memory for a VM than the resource pool has, and for a redundant one than its group has room for; another is looked at when it starts."""
    from . import pool

    pool.refuse_more(instance, int(mib) << 10)
    if uuid := next((uuid for uuid in {instance.uuid} - resting([instance.compute])), None):
        refuse(instance.compute, uuid, int(mib) << 10)


def refuse_move(instance, target):
    from . import apart

    apart.refuse(instance.pk, target)
    dom, leaving = instance.proxy.instance, bool(instance.compute.maintenance)
    if instance.vm_group and Cluster.of(target) != Cluster.of(instance.compute):
        from . import pool

        pool.refuse_share(Cluster.of(target), instance.vm_group, instance.uuid, *pool.size_of(dom.XMLDesc(VIR_DOMAIN_XML_INACTIVE)))
    if dom.isActive():
        facts = dom.info()
        refuse(target, instance.uuid, facts[1], cpus=facts[3] if len(facts) > 3 else 0, leaving=leaving)
    elif strict(target) and not leaving:  # where those that are off count, it takes its part there too
        from . import pool

        if Cluster.of(target).account["mode"] == pool.ALL:
            xml = dom.XMLDesc(VIR_DOMAIN_XML_INACTIVE)
            pool.refuse(target, instance.uuid, *pool.size_of(xml))


@contextmanager
def keeping(*clusters):
    """What is changed inside, a rule, a tag or a VM group, must not make more VMs redundant than the groups that keep room have it for: else all of it is undone
    and OperationError tells why. Only the clusters that have such rules are looked at."""
    before, teams = [], [hosts for cluster in set(clusters) - {None} for hosts in rooms(cluster, list(Compute.objects.filter(
        pk__in=set().union(*map(hosts_in, cluster.redundancy))).order_by("name")))]
    for hosts in teams:
        if len(hosts) == len(kept(hosts[0])) and (found := read(hosts)) and not short(*found, Rules(hosts)):
            before.append((hosts, found))
    with transaction.atomic():
        yield
        for hosts, found in before:
            if pks := short(*found, Rules(hosts)):
                raise util.OperationError(gettext_noop("The redundancy group keeps room for its VMs. With this change, those of these hosts would not all fit on the others: %(hosts)s"),
                                          hosts=", ".join(host.name for host in hosts if host.pk in pks))


def keeping_rules(vms):
    """The same for VMs whose tags or VM group change: only where a rule goes by these."""
    clusters = {Cluster.of(host) for host in {vm.compute for vm in vms}} - {None}
    return keeping(*(cluster for cluster in clusters if cluster.restart_rules.exists()))
