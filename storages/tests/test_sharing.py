from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from libvirt import libvirtError

from computes.models import Cluster, Compute
from operations.models import Operation
from storages.jobs import ClusterPool
from storages.models import ClusterStorage, PoolSharing
from storages.sharing import discover, verify_marker
from vrtManager.util import OperationError


def pool(name="images", kind="netfs"):
    return dict(name=name, type=kind, path="/mnt/" + name, status=1, pool_uuid=name + "-id",
                source_id=[[["nas", ""]], "/" + name, "nfs"] if kind == "netfs" else None,
                size=100, free=10)


class ClusterStorageTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("operator", password="pw"))
        self.hosts = [Compute.objects.create(name=f"kvm{i}", hostname=f"192.0.2.{i}", cluster="lab", type=4)
                      for i in (1, 2)]
        self.cluster = Cluster.objects.get(name="lab")
        self.url = reverse("storage_pools") + "?site=Default&customer=&cluster=lab"
        self.conns = {h.pk: Mock() for h in self.hosts}
        self.a, self.b = self.conns.values()
        self.a.get_storages_info.return_value = [pool(), pool("one"), pool("gfs", "dir")]
        self.b.get_storages_info.return_value = [pool(), pool("gfs", "dir")]
        patcher = patch("storages.sharing.connect", side_effect=lambda h: self.conns[h.pk])
        patcher.start()
        self.addCleanup(patcher.stop)

    @patch("vrtManager.storage.wvmStorage")
    def test_browser_checks_all_hosts(self, storage):
        first, second = Mock(), Mock()
        storage.side_effect = [first, second] * 3
        first.update_volumes.return_value = [dict(name=f, path="/mnt/images/" + f, size=50, allocation=10)
                                             for f in ("disk.raw", "free.qcow2", "linux.iso", "base.img")]
        first.volume_users.return_value = {"/mnt/images/base.img": []}
        second.volume_users.return_value = {"/mnt/images/disk.raw": ["guest"]}
        url = self.url + "&browse=images"
        page = self.client.get(url)
        self.assertContains(page, "kvm2 / guest")
        page = self.client.get(url + "&show=review")
        self.assertEqual([v["name"] for v in page.context["page"]], ["free.qcow2"])
        second.volume_users.side_effect = libvirtError("offline")
        page = self.client.get(url + "&show=review")
        self.assertContains(page, "Usage check incomplete")
        self.assertFalse(page.context["page"].object_list)

    def issue(self, pool, host):
        """What the table says of the pool on the host."""
        row, = (row for row in self.client.get(self.url + "&matrix=1").context["rows"] if row["name"] == pool)
        issue, = (issue for member, _pool, issue in row["cells"] if member.name == host)
        return str(issue)

    def test_inventory_and_warnings(self):
        page = self.client.get(self.url)
        for label in ("New storage pool", "Set backup pool", "Set media pool"):
            self.assertContains(page, label)
        matrix = self.client.get(self.url + "&matrix=1")
        self.assertIn("90 B used · 10 B free · 100 B total", " ".join(matrix.content.decode().split()))
        self.assertContains(matrix, 'aria-valuenow="90"')
        self.assertEqual([r["name"] for r in matrix.context["choices"]], ["images"])
        self.assertEqual([r["name"] for r in matrix.context["candidates"]], ["gfs"])
        self.assertNotContains(matrix, "/mnt/one")
        self.b.get_storages_info.return_value = []
        self.assertContains(self.client.get(self.url + "&matrix=1"), "Create missing definitions")
        self.assertEqual(self.issue("images", "kvm2"), "Missing pool")
        self.b.get_storages_info.return_value = [dict(pool(), status=0)]
        self.assertEqual(self.issue("images", "kvm2"), "Stopped")
        self.b.get_storages_info.side_effect = libvirtError("offline")
        self.assertEqual(self.issue("images", "kvm2"), "Host unreachable")

    def submit(self, **params):
        from operations.jobs import Outcome, finish
        key = uuid4().hex
        response = self.client.post(self.url, dict(members=list(self.conns), submission_key=key, **params))
        self.assertEqual(response.status_code, 302)
        op = Operation.objects.get(kind="pool.cluster", submission_key=key)
        ClusterPool().run(op, Mock())
        finish(op, Outcome(Operation.SUCCEEDED))

    @patch("storages.sharing.verify_marker")
    def test_directory_creation(self, probe):
        for c in self.conns.values():
            c.create_storage.side_effect = lambda *a, conn=c, **kw: conn.get_storages_info.return_value.append(
                pool("cluster", "dir"))
        self.submit(create="1", stg_type="dir", name="cluster", target="/mnt/cluster")
        for c in self.conns.values():
            c.create_storage.assert_called_once_with("dir", "cluster", "", "/mnt/cluster", existing=True)
        probe.assert_called_once()
        self.assertTrue(PoolSharing.objects.get(name="cluster").checked)

    @patch("storages.sharing.verify_marker")
    def test_repair_only_creates_missing_pool(self, probe):
        discover(self.cluster, self.hosts)
        self.b.get_storages_info.return_value = []
        self.b.create_storage_netfs.side_effect = lambda *args: self.b.get_storages_info.return_value.append(pool())
        row = discover(self.cluster, self.hosts)["rows"][0]
        self.submit(mode="repair", pool="images", revision=row["repair"]["revision"])
        self.a.create_storage_netfs.assert_not_called()
        self.b.create_storage_netfs.assert_called_once_with("netfs", "images", "nas", "/images", "nfs", "/mnt/images")
        probe.assert_called_once()

    @patch("storages.sharing.verify_marker")
    def test_repair_starts_only_stopped_host(self, probe):
        discover(self.cluster, self.hosts)
        self.b.get_storages_info.return_value = [dict(pool(), status=0)]
        target = self.b.get_storage.return_value
        target.UUIDString.return_value = "images-id"
        target.create.side_effect = lambda flags: self.b.get_storages_info.return_value[0].update(status=1)
        plan = discover(self.cluster, self.hosts)["rows"][0]["repair"]
        self.assertEqual(plan["stopped"], self.hosts[1:])
        self.submit(mode="repair", pool="images", revision=plan["revision"])
        target.create.assert_called_once_with(0)
        self.a.get_storage.assert_not_called()
        probe.assert_called_once()

    def test_repair_refuses_stale_preview(self):
        discover(self.cluster, self.hosts)
        self.b.get_storages_info.return_value = []
        plan = discover(self.cluster, self.hosts)["rows"][0]["repair"]
        self.a.get_storages_info.return_value = [dict(pool(), pool_uuid="other")]
        with self.assertRaises(OperationError):
            self.submit(mode="repair", pool="images", revision=plan["revision"])
        self.b.create_storage_netfs.assert_not_called()

    def test_marker_cleanup_on_failure(self):
        self.b._find_volume.return_value = None
        with self.assertRaises(OperationError):
            verify_marker([self.a, self.b], "gfs", [])
        self.a.upload_volume.return_value.delete.assert_called_once_with(0)

    @patch("vrtManager.backup.target_pool")
    @patch("storages.sharing.verify_marker")
    def test_media(self, probe, target):
        self.submit(role="media", pool="images")
        self.assertEqual(Compute.objects.filter(iso_pool="images").count(), 2)
        self.assertEqual(ClusterStorage.objects.get().media, "images")
        self.b.get_storages_info.return_value = [dict(pool(), refresh_failed=True)]
        self.assertEqual(self.issue("images", "kvm2"), "Refresh failed · check mount")

    @patch("vrtManager.backup.target_pool")
    @patch("storages.sharing.verify_marker")
    def test_backup(self, probe, target):
        target.return_value.UUIDString.return_value = "images-id"
        self.submit(role="backup", pool="images")
        self.assertEqual(ClusterStorage.objects.get().backup.pools.count(), 2)
        self.b.get_storages_info.return_value = []
        result = discover(self.cluster, self.hosts)
        self.assertTrue(result["rows"][0]["is_backup"])
        self.assertFalse(result["rows"][0]["eligible"])
        self.b.create_storage_netfs.side_effect = lambda *args: self.b.get_storages_info.return_value.append(
            dict(pool(), pool_uuid="recreated"))
        self.submit(mode="repair", pool="images", revision=result["rows"][0]["repair"]["revision"])
        bindings = ClusterStorage.objects.get().backup.pools
        self.assertEqual(bindings.get(compute=self.hosts[1]).pool_uuid, "recreated")
        self.assertEqual(bindings.get(compute=self.hosts[0]).pool_uuid, "images-id")

    def test_directory_needs_verification(self):
        with self.assertRaises(OperationError):
            self.submit(role="backup", pool="gfs")
        self.assertFalse(ClusterStorage.objects.exists())
