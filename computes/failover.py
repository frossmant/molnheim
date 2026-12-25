"""Where a VM may start again: on the host chosen for it, else on the hosts that its host's group fails over to, else on any other of the cluster."""
from .models import Cluster


def near(failover, host, hosts):
    """The keys of the other hosts that a VM of the host may start on. failover: {group: [the groups it fails over to]}; one without an entry goes anywhere."""
    groups = failover.get(host.host_group) if host.host_group else None
    return {other.pk for other in hosts if other.pk != host.pk and (not groups or other.host_group in groups)}


class Where:
    def __init__(self, hosts, failover=None):
        """hosts: all of one cluster."""
        if failover is None:
            cluster = Cluster.of(hosts[0]) if hosts else None
            failover = cluster.failover if cluster else {}
        self.pks = {host.pk for host in hosts}
        self.near = {host.pk: near(failover, host, hosts) for host in hosts}

    def of(self, vm):
        """The keys of the hosts for the VM. One that is on its chosen host already, or whose chosen host left the cluster, goes as the others."""
        if vm.failover_host_id in self.pks and vm.failover_host_id != vm.compute_id:
            return {vm.failover_host_id}
        return self.near.get(vm.compute_id, set())
