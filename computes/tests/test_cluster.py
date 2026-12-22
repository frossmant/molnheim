from unittest.mock import MagicMock, patch

from django.test import TestCase

from computes.cluster import groups, inspect_cluster
from computes.models import Compute


class ClusterTests(TestCase):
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
