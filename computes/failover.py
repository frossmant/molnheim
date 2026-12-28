"""Where a VM may start again: on the host chosen for it, else on the hosts that its redundancy group fails over to. A host may be in several groups, a VM is in
one at most (computes.focus says in which). A host in none: nowhere."""
from types import SimpleNamespace

from .models import Cluster

BEHAVIOUR = ("on_crash", "crash_others", "on_hang", "lost_after", "failback")  # fields of Cluster, which are for the hosts in no redundancy group


def key(group):
    """What its VMs remember: whatever its name becomes."""
    return group.get("id") or group.get("name", "")


def hosts_in(group):
    return {pk for side in group["sides"] for pk in side["hosts"]}


def groups_of(cluster, host):
    """The redundancy groups of the host (its key), in the order they have in the cluster."""
    return [group for group in cluster.redundancy if host in hosts_in(group)] if cluster else []


def everyone(groups):
    """Of the groups of a host the one that has all its VMs, but those added to another, or None: there is one at most."""
    return next((group for group in groups if group.get("everyone")), None)


def group_of(cluster, host):
    """The redundancy group for a VM of the host that is to be in one, but does not say which; or None."""
    groups = groups_of(cluster, host)
    return everyone(groups) or next(iter(groups), None)


def does(cluster, group):
    """What is done with the VMs of the group (None: of hosts in no group) when one crashes or freezes, and when their host is lost."""
    said = (group or {}).get("behaviour", {})
    return SimpleNamespace(**{name: said.get(name, getattr(cluster, name)) for name in BEHAVIOUR})


def behaviour(cluster, host):
    """What is done with the host (its key) and with its VMs that are in no group, as its groups say, else the cluster. It is lost after the shortest time that one
    of them has: then it is switched off, and the VMs of all start elsewhere. A frozen VM is forced off only where all of them do that."""
    said = [does(cluster, group) for group in groups_of(cluster, host)] or [does(cluster, None)]
    return SimpleNamespace(on_crash=said[0].on_crash, crash_others=any(one.crash_others for one in said), lost_after=min(one.lost_after for one in said),
                           failback=any(one.failback for one in said), on_hang=Cluster.RESTART if all(one.on_hang == Cluster.RESTART for one in said) else Cluster.TELL)


def order(group, host):
    """[the other hosts of the group that its VMs on the host go to, side by side, in the order in which the sides are taken]"""
    sides = [set(side["hosts"]) for side in group["sides"]]
    own = next(side for side in sides if host in side)
    rows = [own] if group.get("same") or group["mode"] == "pool" else []
    return [side - {host} for side in [*rows, *(side for side in sides if side is not own)]]


class Where:
    def __init__(self, hosts, cluster=None):
        """hosts: all of one cluster, which may be given."""
        self.hosts, self.cluster = hosts, cluster or (Cluster.of(hosts[0]) if hosts else None)
        self.pks, self._home = {host.pk for host in hosts}, None
        # by (group, host): where its VMs may go, and the sides to take first: the next one is for the VMs that the ones before it cannot take
        self.near, self.first, self.default, self.sides = {}, {}, {}, {}
        for host in hosts:
            groups = groups_of(self.cluster, host.pk)
            for group in groups:
                sides = [side & self.pks for side in order(group, host.pk)]
                self.near[key(group), host.pk] = set().union(*sides)
                self.first[key(group), host.pk] = [set().union(*sides[:upto]) for upto in range(1, len(sides))]
            if groups:
                self.default[host.pk] = key(group_of(self.cluster, host.pk))
        # {group: the hosts of its sides, which may be lost all at once}; one that is one side has none
        for group in self.cluster.redundancy if self.cluster else ():
            sides = [tuple(pk for pk in side["hosts"] if pk in self.pks) for side in group["sides"]] if group["mode"] != "pool" else []
            self.sides[key(group)] = [side for side in sides if 1 < len(side) < len(hosts)]

    def group(self, vm):
        """The key of the group whose hosts are for the VM: its own, or for one in none that of its host."""
        if self._home is None:
            from .focus import answers

            self._home = {pk: answer.group for pk, answer in answers(self.hosts, self.cluster).items() if answer.group}
        return self._home.get(vm.pk) or self.default.get(vm.compute_id, "")

    def takers(self, host):
        """The keys of the hosts that VMs of the host (its key) may go to, whatever their group."""
        return set().union(*(pks for (_group, pk), pks in self.near.items() if pk == host))

    def of(self, vm):
        """The keys of the hosts for the VM. One that is on its chosen host already, or whose chosen host left the cluster, goes as the others."""
        if vm.failover_host_id in self.pks and vm.failover_host_id != vm.compute_id:
            return {vm.failover_host_id}
        return self.near.get((self.group(vm), vm.compute_id), set())

    def of_first(self, vm):
        """[the hosts to take first, those and the next ones, ...]: the more of these a host is missing from, the later it comes."""
        may = self.of(vm)
        return [pks & may for pks in self.first.get((self.group(vm), vm.compute_id), ()) if pks & may]
