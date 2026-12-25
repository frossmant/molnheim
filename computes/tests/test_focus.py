"""What a cluster is for: the wizard that makes one, and the equal each host needs for high availability."""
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
        self.new, self.place = reverse("cluster_new"), "customer=&site=Default"
        # two of 2 TiB, of which one shows a little less, and two of 4 TiB
        self.small, self.twin, self.large, self.larger = (self.host(f"kvm0{n}", ram) for n, ram in enumerate((2048, 2044, 4096, 4096)))

    def host(self, name, ram, cpus=64):
        host = Compute.objects.create(name=name, hostname=name, type=2)
        if ram:
            HostSample.objects.create(compute=host, online=True, cores=cpus, ram=ram * GIB)
        return host

    def make(self, name, goal, *hosts, **more):
        return self.client.post(self.new, {"name": name, "place": self.place, "goal": goal, "hosts": [host.pk for host in hosts], "placement_rule": "balanced", **more})

    def test_the_wizard(self):
        page = self.client.get(self.new + "?customer=&site=Default")
        self.assertContains(page, '<option value="customer=&amp;site=Default" selected>Default / Default</option>', html=True)
        self.assertContains(page, 'value="full" checked')
        self.assertContains(page, "2048 GiB, 64 CPUs")
        self.assertRedirects(self.make("one", "full", self.small, recover="on", placement_rule="cpu"), reverse("computes") + "?site=Default&customer=&cluster=one", fetch_redirect_response=False)
        one = Cluster.objects.get(name="one")
        self.assertEqual((one.goal, one.placement_rule, one.automation["recover"], one.automation["balance"]), ("full", "cpu", True, False))
        self.assertEqual(focus.members(one), [self.small])
        self.make("two", "vital", self.large, tag="critical, db")
        two = Cluster.objects.get(name="two")
        self.assertEqual((two.goal, [tag.name for tag in two.vital_tags.all()], two.automation), ("vital", ["critical", "db"], {}))
        for name, goal, more, text in (("one", "full", {}, "This cluster already exists."), ("x", "vital", {"tag": ""}, "Choose the tag"),
                                       ("x", "other", {}, "Choose what the cluster is for."), (" ", "full", {}, "Write a name"), ("x", "full", {"place": "site=Fake"}, "Choose where")):
            with self.subTest(text=text):
                self.assertContains(self.make(name, goal, **more), text)
        self.assertFalse(Cluster.objects.filter(name="x").exists())
        self.client.force_login(get_user_model().objects.create_user("plain"))
        self.make("mine", "full")
        self.assertFalse(Cluster.objects.filter(name="mine").exists())

    def test_high_availability_needs_an_equal_for_each_host(self):
        self.assertContains(self.make("ha", "all", self.small), "These have none: kvm00 (2048 GiB, 64 CPUs)")
        self.assertContains(self.make("ha", "all", self.small, self.twin, self.large), "These have none: kvm02 (4096 GiB, 64 CPUs)")
        slower = self.host("slower", 4096, cpus=32)
        self.assertContains(self.make("ha", "all", self.large, slower), "kvm02 (4096 GiB, 64 CPUs), slower (4096 GiB, 32 CPUs)")
        self.assertContains(self.make("ha", "all", self.small, self.twin, self.host("unread", None)), "high availability cannot be checked: unread")
        self.assertFalse(Cluster.objects.filter(name="ha").exists())
        self.make("mixed", "full", slower)  # the others may differ
        self.make("ha", "all", self.small, self.twin, self.large, self.larger)
        self.assertEqual(len(focus.members(Cluster.objects.get(name="ha"))), 4)
        self.make("empty", "all")  # its hosts may come later
        self.assertTrue(Cluster.objects.filter(name="empty").exists())

    def test_it_stays_so_when_the_cluster_changes(self):
        self.make("ha", "all", self.small, self.twin)
        ha = Cluster.objects.get(name="ha")
        url = reverse("placement") + f"?manage={ha.pk}&dialog="

        def members(*hosts):
            return self.client.post(url + "members", {"revision": self.client.get(url + "members").context["revision"], "hosts": [host.pk for host in hosts]})
        self.assertContains(members(self.small, self.twin, self.large), "These have none: kvm02")
        self.assertEqual(len(focus.members(ha)), 2)
        self.assertEqual(members(self.small, self.twin, self.large, self.larger).status_code, 302)
        self.assertEqual(len(focus.members(ha)), 4)
        self.assertEqual(focus.unequal(), [])
        HostSample.objects.create(compute=self.larger, online=True, cores=64, ram=1024 * GIB)  # memory taken out
        self.assertEqual([row["host"].name for row in focus.unequal()], ["kvm02", "kvm03"])
        self.assertContains(self.client.get(reverse("attention")), "has no other host like this one (4096 GiB, 64 CPUs)")
        # renamed all the same, and for capacity it is no fault
        form = {"datacenter": "Default", "customer": "", "cluster": "was-ha", "placement_rule": "cpu"}
        self.client.post(url + "edit", {**form, "revision": self.client.get(url + "edit").context["revision"], "goal": "all"})
        ha.refresh_from_db()
        self.assertEqual((ha.name, ha.goal), ("was-ha", "all"))
        save = reverse("cluster_focus", args=[ha.pk])
        self.client.post(save, {"goal": "full"})
        self.assertEqual(focus.unequal(), [])
        self.client.post(save, {"goal": "all"})
        ha.refresh_from_db()
        self.assertEqual(ha.goal, "full")
