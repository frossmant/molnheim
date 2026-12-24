from unittest.mock import MagicMock, patch

from django.test import TestCase
from libvirt import libvirtError

from computes.cluster import groups, inspect_cluster
from computes.models import Compute
from vrtManager.util import HostBusy


class ClusterTests(TestCase):
    def test_tree_scopes_match_full_path(self):
        from types import SimpleNamespace
        from computes.inventory import scoped, tree

        hosts = [Compute.objects.create(name=str(i), hostname=str(i), type=1, datacenter=site,
                                        customer=customer, cluster="lab")
                 for i, (site, customer) in enumerate([("East", ""), ("East", "Acme"), ("West", "")])]
        request = SimpleNamespace(user=SimpleNamespace(is_superuser=True),
                                  GET={"site": "East", "customer": "", "cluster": "lab"})
        self.assertEqual(scoped(request, hosts), hosts[:1])
        self.assertEqual(tree(request, hosts)["scope_query"], "site=East&customer=&cluster=lab")

    @patch("computes.cluster.wvmInstances")
    def test_only_peers_checked(self, connect):
        a, b, outsider = [Compute.objects.create(name=name, hostname=name, type=1, cluster="lab")
                          for name in ("a", "b", "c")]
        outsider.customer = "other"
        outsider.save()
        self.assertEqual(groups(), [[a, b]])
        source, peer = MagicMock(), MagicMock()
        connect.side_effect = [source, peer]
        source.get_storages.return_value = ["images"]
        vm = MagicMock()
        vm.name.return_value = "web"
        source.wvm.listAllDomains.return_value = [vm]
        peer.missing_disks.return_value = [("vda", "web.img")]
        self.assertEqual(list(inspect_cluster([a, b])), [
            (b, "Storage pool", "images"), (b, "a / web · vda", "web.img")])

    @patch("computes.cluster.wvmInstances")
    def test_a_host_that_is_down_or_busy_is_not_one_without_storage(self, connect):
        hosts = [Compute.objects.create(name=name, hostname=name, type=1, cluster="lab") for name in ("a", "b", "c")]
        up = MagicMock()
        up.get_storages.return_value = ["images"]
        up.wvm.listAllDomains.return_value = []
        connect.side_effect = [up, libvirtError("no route"), HostBusy("late")]
        self.assertEqual(list(inspect_cluster(hosts)), [])
        connect.side_effect = [up, MagicMock(get_storages=MagicMock(side_effect=libvirtError("gone"))), up]
        self.assertEqual(list(inspect_cluster(hosts)), [(hosts[1], "Cluster storage", "Unavailable")])

    def test_hosts_with_one_reason_share_a_line(self):
        from types import SimpleNamespace
        from instances.views import why_unreachable

        hosts = [SimpleNamespace(name=name, hostname=address, connection_error=error.replace("@", address))
                 for name, address, error in (("a", "192.0.2.1", "connect to @: no route"), ("b", "192.0.2.2", "connect to @: no route"), ("c", "192.0.2.3", "@ refused"))]
        self.assertEqual(why_unreachable(hosts), [(["a", "b"], "connect to …: no route"), (["c"], "192.0.2.3 refused")])
