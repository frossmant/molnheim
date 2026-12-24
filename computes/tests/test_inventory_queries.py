from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from computes.models import Cluster, Compute
from instances.models import Instance
from storages.models import ClusterStorage
from vmbackups.models import BackupTarget, BackupTargetPool
from vmbackups.utils import host_targets, targets_by_host


class InventoryQueriesTests(TestCase):
    """The database is asked once for all VMs and hosts, not once for each."""

    def add_vms(self, host, names):
        for name in names:
            Instance.objects.create(compute=host, name=name, uuid=f"{host.pk}-{name}")

    def queries(self, url):
        self.client.get(url)
        with CaptureQueriesContext(connection) as found:
            self.assertEqual(self.client.get(url).status_code, 200)
        return len(found)

    def test_more_vms_ask_no_more(self):
        self.client.force_login(get_user_model().objects.create_superuser("boss"))
        host = Compute.objects.create(name="kvm1", hostname="192.0.2.1", type=4)
        self.add_vms(host, ("a", "b"))
        url = reverse("computes")
        before = self.queries(url)
        self.add_vms(host, [f"vm{n}" for n in range(12)])
        self.assertEqual(self.queries(url), before)

    def test_the_targets_of_many_hosts_are_those_of_each(self):
        hosts = [Compute.objects.create(name=f"kvm{n}", hostname=f"192.0.2.{n}", cluster=cluster, type=4)
                 for n, cluster in enumerate(("lab", "lab", "live", ""), 1)]
        first, second = (BackupTarget.objects.create(name=name) for name in ("nas", "other"))
        for host in hosts:
            for target in (first, second):
                BackupTargetPool.objects.create(target=target, compute=host, pool=target.name, pool_uuid=target.name)
        BackupTargetPool.objects.filter(compute=hosts[1], target=second).delete()
        ClusterStorage.objects.create(cluster=Cluster.objects.get(name="lab"), backup=second)
        with self.assertNumQueries(4):  # the hosts, their tags, what the clusters name, the targets
            found = targets_by_host(Compute.objects.order_by("pk"))
        self.assertEqual(found, {host.pk: list(host_targets(host).order_by("name")) for host in hosts})
        self.assertEqual([len(found[host.pk]) for host in hosts], [1, 0, 2, 2])
