"""Where a VM may start again: on the host chosen for it, else on the hosts that its host's redundancy group fails over to. A host in none: nowhere."""
from types import SimpleNamespace

from .models import Cluster

BEHAVIOUR = ("on_crash", "crash_others", "on_hang", "lost_after", "failback")  # fields of Cluster, which are for the hosts in no redundancy group


def group_of(cluster, host):
    """The redundancy group of the host (its key), or None."""
    return next((group for group in cluster.redundancy for side in group["sides"] if host in side["hosts"]), None) if cluster else None


def behaviour(cluster, host):
    """What is done when a VM of the host (its key) crashes or freezes, and when the host is lost: as its redundancy group says, else the cluster. everyone:
    all VMs of the group are redundant, not only those added to it."""
    group = group_of(cluster, host) or {}
    said = group.get("behaviour", {})
    return SimpleNamespace(id=group.get("id", ""), everyone=bool(group.get("everyone")), **{name: said.get(name, getattr(cluster, name)) for name in BEHAVIOUR})


def near(failover, host, hosts):
    """The keys of the other hosts that a VM of the host may start on. failover: {group: [the groups it fails over to]}; one without an entry goes nowhere."""
    groups = failover.get(host.host_group, ())
    return {other.pk for other in hosts if other.pk != host.pk and other.host_group and other.host_group in groups}


class Where:
    def __init__(self, hosts, failover=None):
        """hosts: all of one cluster."""
        if failover is None:
            cluster = Cluster.of(hosts[0]) if hosts else None
            failover = cluster.failover if cluster else {}
        self.pks = {host.pk for host in hosts}
        # the sides are taken in their order: the next one is for the VMs that the ones before it cannot take
        self.first = {}
        for host in hosts:
            order = [{other.pk for other in hosts if other.pk != host.pk and other.host_group == name} for name in failover.get(host.host_group, ())]
            self.first[host.pk] = [set().union(*order[:upto]) for upto in range(1, len(order))]
        # the hosts of a side, which may be lost all at once
        sides = {}
        for host in hosts:
            if any(name != host.host_group for name in failover.get(host.host_group, ())):  # not of a group that is one side
                sides.setdefault(host.host_group, []).append(host.pk)
        self.sides = [tuple(pks) for pks in sides.values() if len(pks) > 1 and len(pks) < len(hosts)]
        self.near = {host.pk: near(failover, host, hosts) for host in hosts}

    def of(self, vm):
        """The keys of the hosts for the VM. One that is on its chosen host already, or whose chosen host left the cluster, goes as the others."""
        if vm.failover_host_id in self.pks and vm.failover_host_id != vm.compute_id:
            return {vm.failover_host_id}
        return self.near.get(vm.compute_id, set())

    def of_first(self, vm):
        """[the hosts to take first, those and the next ones, ...]: the more of these a host is missing from, the later it comes."""
        may = self.of(vm)
        return [pks & may for pks in self.first.get(vm.compute_id, ()) if pks & may]
