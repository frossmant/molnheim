"""What the forms offer of a host's storage pools, and the line of the dashboard about groups."""
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.template import Context, Template
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from computes.models import Cluster, Compute, PowerGroup
from computes.views import host_pools
from instances import dashboard
from instances.models import Instance
from instances.own_vm import likely_pool

GIB = 2**30


def fact(free, shared=False, isos=False):
    return {"free": free * GIB, "shared": shared, "isos": isos}


class PoolOfferTests(SimpleTestCase):
    def pick(self, facts, names=None):
        with patch("instances.own_vm.vm_pools", return_value=sorted(facts) if names is None else names):
            return likely_pool(MagicMock(), MagicMock(), facts)

    def test_a_disk_goes_to_the_likely_pool(self):
        self.assertEqual(self.pick({"iso": fact(900, True, True), "local": fact(500), "nfs-a": fact(50, True), "nfs-b": fact(80, True)}), "nfs-b")
        self.assertEqual(self.pick({"a": fact(5), "b": fact(50)}), "b")
        self.assertEqual(self.pick({"iso": fact(9, isos=True)}), "iso")  # the only one
        self.assertEqual(self.pick({"backup": fact(9)}, []), "backup")
        self.assertEqual(self.pick({}), "")

    def test_the_options_tell_the_free_space(self):
        page = Template("{% load common_tags %}{% pool_options pools facts 'b' without='c' %}").render(
            Context({"pools": ["a", "b", "c", "<d>"], "facts": {"a": fact(1536), "b": fact(0)}}))
        self.assertEqual(page.replace("\xa0", " ").splitlines(), [
            '<option value="a">a · 1.5 TiB free</option>', '<option value="b" selected>b · 0 B free</option>', '<option value="&lt;d&gt;">&lt;d&gt;</option>'])


class HostPoolTests(TestCase):
    def test_a_host_shows_the_pool_with_its_disks_first(self):
        host = Compute.objects.create(name="a", hostname="a", login="u", type=2, iso_pool="iso")
        rows = [{"name": name, "status": True, "size": size * GIB, "free": free * GIB} for name, size, free in (("iso", 900, 0), ("default", 100, 99), ("vms", 500, 100))]
        with patch("computes.views.wvmStorages") as storages:
            storages.return_value.get_storages_info.return_value = [*rows, {"name": "odd", "status": True, "size": None, "free": None}]
            found = host_pools(host)
        self.assertEqual([found["pool"]["name"], *(pool["name"] for pool in found["more_pools"])], ["vms", "default", "odd", "iso"])


class GuardedTests(TestCase):
    def test_the_line_about_groups(self):
        host = Compute.objects.create(name="a", hostname="a", login="u", type=2, customer="C", datacenter="S", cluster="lab")
        cluster = Cluster.objects.get_or_create(customer="C", datacenter="S", name="lab")[0]
        Instance.objects.create(compute=host, name="web", uuid="u1")
        self.assertIsNone(dashboard.guarded(None))
        PowerGroup.objects.create(cluster=cluster, name="Nights", resting={"vms": {"u1": {"is": "off"}}})
        self.assertEqual(dashboard.guarded(None), {"all": 1, "on": 0, "look": 0, "shut": 1})
        self.assertIsNone(dashboard.guarded([]))
        self.client.force_login(User.objects.create_superuser("boss"))
        self.assertContains(self.client.get("/"), "1 VM is shut down to save power")


class CornerTests(TestCase):
    def test_a_long_change_is_told_in_short(self):
        from operations.models import Operation

        boss = User.objects.create_superuser("boss")
        self.client.force_login(boss)
        for action in ("tags blue: a", 'redundancy group "Main": A one | B two' + ", and more" * 9):
            Operation.objects.create(kind="panel.change", submission_key=action[:20], user=boss, username="boss", resource="panel:settings", resource_label="Cluster",
                                     state=Operation.SUCCEEDED, params={"action": action}, result={"action": action}, phase=action, finished_at=timezone.now())
        page = self.client.get(reverse("activity"))
        self.assertContains(page, "Tags blue: a</span>")
        self.assertContains(page, "Redundancy group &quot;Main&quot;</span>")
