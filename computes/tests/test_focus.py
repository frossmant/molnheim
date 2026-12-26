"""A new cluster in the wizard, and what a redundancy group that keeps room asks of its hosts."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from computes import focus
from computes.models import Cluster, Compute
from instances.models import HostSample

GIB = 2**30


class FocusTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("focus_admin", "a@example.com", "x"))
        self.enterContext(patch("computes.views.read_hosts"))
        self.enterContext(patch("computes.spare.lacking", return_value=[]))
        self.enterContext(patch("computes.spare.read", return_value=None))
        self.new, self.place = reverse("cluster_new"), "customer=&site=Default"
        # two of 2 TiB, of which one shows a little less, and two of 4 TiB
        self.small, self.twin, self.large, self.larger = (self.host(f"kvm0{n}", ram) for n, ram in enumerate((2048, 2044, 4096, 4096)))

    def host(self, name, ram, cpus=64):
        host = Compute.objects.create(name=name, hostname=name, type=2)
        if ram:
            HostSample.objects.create(compute=host, online=True, cores=cpus, ram=ram * GIB)
        return host

    def make(self, name, *hosts, mode="", **more):
        return self.client.post(self.new, {"name": name, "place": self.place, "hosts": [host.pk for host in hosts], "placement_rule": "balanced", "mode": mode, "vms": "all",
                                           "group_name": "Main", **({f"at-{host.pk}": "a" for host in hosts} if mode == "pool" else {}), **more})

    def test_the_wizard(self):
        page = self.client.get(self.new + "?customer=&site=Default")
        self.assertContains(page, '<option value="customer=&amp;site=Default" selected>Default / Default</option>', html=True)
        self.assertContains(page, "2048 GiB, 64 CPUs")
        self.assertRedirects(self.make("one", self.small, balance="on", placement_rule="cpu"), reverse("computes") + "?site=Default&customer=&cluster=one", fetch_redirect_response=False)
        one = Cluster.objects.get(name="one")
        self.assertEqual((one.placement_rule, one.automation["balance"], one.redundancy), ("cpu", True, []))
        sides = {f"at-{self.small.pk}": "a", f"at-{self.twin.pk}": "b"}
        self.assertContains(self.make("sides", self.small, mode="standby", **sides), "Put at least one host in A and one in B")
        self.make("sides", self.small, self.twin, mode="standby", **sides)
        self.assertEqual(Compute.objects.get(pk=self.twin.pk).host_group, "Main: B")
        group = Cluster.objects.get(name="sides").redundancy[0]
        self.assertEqual((group["sides"][0], group["everyone"], group["room"]), ({"hosts": [self.small.pk]}, True, False))
        self.make("back", self.small)  # it leaves the group, which ends
        self.assertEqual(Cluster.objects.get(name="sides").redundancy, [])
        self.assertEqual(focus.members(Cluster.objects.get(name="back")), [self.small])
        self.make("two", self.large)
        self.assertEqual(Cluster.objects.get(name="two").automation, {})
        for name, more, text in (("one", {}, "This cluster already exists."), (" ", {}, "Write a name"), ("x", {"place": "site=Fake"}, "Choose where"),
                                 ("x", {"mode": "other"}, "Choose which hosts take over")):
            with self.subTest(text=text):
                self.assertContains(self.make(name, **more), text)
        self.assertFalse(Cluster.objects.filter(name="x").exists())
        self.client.force_login(get_user_model().objects.create_user("plain"))
        self.make("mine")
        self.assertFalse(Cluster.objects.filter(name="mine").exists())

    def test_room_needs_an_equal_for_each_host(self):
        def make(*hosts):
            return self.make("ha", *hosts, mode="pool", room="on")
        self.assertContains(make(self.small, self.large), "These have none: kvm00 (2048 GiB, 64 CPUs), kvm02 (4096 GiB, 64 CPUs)")
        self.assertContains(make(self.small, self.twin, self.large), "These have none: kvm02 (4096 GiB, 64 CPUs)")
        slower = self.host("slower", 4096, cpus=32)
        self.assertContains(make(self.large, slower), "kvm02 (4096 GiB, 64 CPUs), slower (4096 GiB, 32 CPUs)")
        self.assertContains(make(self.small, self.twin, self.host("unread", None)), "the room cannot be checked: unread")
        self.assertFalse(Cluster.objects.filter(name="ha").exists())
        self.make("mixed", self.large, slower, mode="pool")  # as far as there is room: they may differ
        self.assertTrue(Cluster.objects.filter(name="mixed").exists())
        make(self.small, self.twin, self.large, self.larger)
        self.assertEqual(len(focus.members(Cluster.objects.get(name="ha"))), 4)

    def test_health_tells_when_an_equal_is_gone(self):
        self.make("ha", self.small, self.twin, self.large, self.larger, mode="pool", room="on")
        self.assertEqual(focus.unequal(), [])
        HostSample.objects.create(compute=self.larger, online=True, cores=64, ram=1024 * GIB)  # memory taken out
        self.assertEqual([row["host"].name for row in focus.unequal()], ["kvm02", "kvm03"])
        self.assertContains(self.client.get(reverse("attention")), "has no other host like this one (4096 GiB, 64 CPUs)")
        ha = Cluster.objects.get(name="ha")
        url = reverse("placement") + f"?manage={ha.pk}&dialog=edit"  # renamed all the same
        self.client.post(url, {"datacenter": "Default", "customer": "", "cluster": "was-ha", "placement_rule": "cpu", "revision": self.client.get(url).context["revision"]})
        ha.refresh_from_db()
        self.assertEqual((ha.name, len(ha.redundancy)), ("was-ha", 1))
        ha.redundancy[0]["room"] = False
        ha.save()
        self.assertEqual(focus.unequal(), [])
