import json
from datetime import time

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from computes import cover
from computes.models import Cluster, Compute, Tag
from instances import chosen
from instances.models import Instance, SnapshotPolicy
from power.models import StartOrder
from vmbackups.models import BackupPolicy, BackupTarget


class ChosenTests(TestCase):
    """Which VMs a schedule is for, and what the pages tell of it."""

    def setUp(self):
        self.boss = User.objects.create_superuser("boss", "b@example.com", "pw")
        self.client.force_login(self.boss)
        self.host = Compute.objects.create(name="h1", hostname="h1", login="root", datacenter="S", customer="C", cluster="lab", type=2)
        self.cluster = Cluster.of(self.host)
        self.scope = "?site=S&customer=C&cluster=lab"
        self.web, self.db, self.other = (Instance.objects.create(compute=self.host, name=name, uuid=name, vm_group=group) for name, group in (
            ("web", "Shop"), ("db", "Shop / Data"), ("other", "Shopping")))
        self.shop = [[self.cluster.pk, "Shop"]]
        self.target = BackupTarget.objects.create(name="nas")

    def names(self, vms):
        return sorted(vm.name for vm in vms)

    def policy(self, **fields):
        return BackupPolicy.objects.create(name="Nightly", target=self.target, time=time(1), keep=3, owner=self.boss, **fields)

    def test_a_vm_group_brings_those_inside_it_and_later_ones(self):
        policy = self.policy(vm_groups=self.shop)
        self.assertEqual(self.names(policy.vms()), ["db", "web"])
        Instance.objects.filter(pk=self.other.pk).update(vm_group="Shop / Data / New")
        self.assertEqual(self.names(policy.vms()), ["db", "other", "web"])
        self.assertEqual(chosen.covering(BackupPolicy, Instance.objects.get(pk=self.other.pk)), [policy])
        self.assertIn("Shop", self.client.get(reverse("vmbackups:policies")).content.decode())

    def test_all_forms_offer_the_same(self):
        value = json.dumps(self.shop[0])
        page = self.client.get(reverse("instances:snapshot_schedule_new"))
        self.assertContains(page, f"{self.cluster.name} · Shop / Data")
        data = {"name": "S", "scope": "group", "vm_groups": [value], "instances": [self.other.pk], "time": "02:00", "weekdays": ["0"], "keep": 2, "enabled": "on"}
        self.client.post(reverse("instances:snapshot_schedule_new"), data)
        made = SnapshotPolicy.objects.get()
        self.assertEqual((made.vm_groups, self.names(made.vms()), made.instances.count()), (self.shop, ["db", "web"], 0))
        self.client.post(reverse("instances:snapshot_schedule", args=[made.pk]), {**data, "scope": "compute", "compute": self.host.pk})
        made.refresh_from_db()
        self.assertEqual((made.vm_groups, self.names(made.vms())), ([], ["db", "other", "web"]))
        self.client.post(reverse("instances:snapshot_schedule_new"), {**data, "name": "None", "vm_groups": []})
        self.assertEqual(SnapshotPolicy.objects.count(), 1)

    def test_a_group_that_is_used_follows_its_new_name_and_is_not_removed(self):
        policy = self.policy(vm_groups=[[self.cluster.pk, "Shop / Data"], [self.cluster.pk + 1, "Shop"]])
        self.assertEqual(chosen.users_of(self.cluster, "Shop"), ["Nightly"])
        self.assertEqual(chosen.users_of(self.cluster, "Shopping"), [])
        chosen.rename(self.cluster, "Shop", "Store")
        policy.refresh_from_db()
        self.assertEqual(policy.vm_groups, [[self.cluster.pk, "Store / Data"], [self.cluster.pk + 1, "Shop"]])

    def test_the_start_order_is_at_the_cluster(self):
        page = self.client.get(reverse("availability") + self.scope)
        self.assertContains(page, "add-vms")
        back = self.client.post(reverse("power:order"), {"cluster": self.cluster.pk, "vm": [self.web.pk]})
        self.assertRedirects(back, reverse("availability") + self.scope + "#order", fetch_redirect_response=False)
        self.assertContains(self.client.get(reverse("availability") + self.scope), f"place-{StartOrder.objects.get().pk}")
        self.assertContains(self.client.get(reverse("power:index")), "1 VM with a number")

    def test_protection(self):
        self.policy(vm_groups=self.shop)
        StartOrder.objects.create(instance=self.web, place=4)
        vms = {vm.name: vm for vm in cover.rows(list(Instance.objects.select_related("compute")), self.cluster)}
        self.assertEqual([vms["web"].cover[key][0] for key in ("backup", "snapshots", "redundancy", "order")], ["look", "none", "none", "good"])
        self.assertEqual((vms["other"].cover["backup"][0], vms["other"].gaps), ("bad", ["backup"]))
        page = self.client.get(reverse("protection") + self.scope + "&show=order")
        self.assertEqual(self.names(vm for vm, _parts in page.context["rows"]), ["db", "other"])
        self.assertContains(self.client.get(reverse("instances:protection", args=[self.web.pk])), "Number 4")

    def test_what_a_choice_is_now(self):
        url = reverse("instances:chosen_vms")
        tag = Tag.objects.create(name="prod")
        self.web.tags.add(tag)
        for query, text in (({"scope": "group", "vm_groups": json.dumps(self.shop[0])}, "2 VMs now: db, web"), ({"scope": "tag", "tag": tag.pk}, "1 VM now: web"),
                            ({"scope": "compute", "compute": self.host.pk}, "3 VMs now: db, other, web"), ({"scope": "group", "vm_groups": "[1"}, ""),
                            ({"scope": "tag", "tag": "x"}, ""), ({"scope": "tag", "tag": 999}, "No VM now."), ({}, "")):
            with self.subTest(query=query):
                self.assertEqual(self.client.get(url, query).json(), {"text": text})
        self.client.force_login(User.objects.create_user("u"))
        self.assertNotEqual(self.client.get(url).status_code, 200)

    def test_several_vms_are_added_from_the_protection_page(self):
        policy = self.policy()
        self.policy_of_group = BackupPolicy.objects.create(name="All", target=self.target, time=time(1), keep=3, vm_groups=self.shop)
        url = lambda kind: reverse("cover_add", args=[self.cluster.pk, kind])
        both = [self.web.pk, self.db.pk]
        page = self.client.get(url("backup"), {"vm": both})
        self.assertEqual([row.name for row in page.context["policies"]], ["Nightly"])
        self.assertContains(self.client.post(url("backup"), {"vm": both, "schedule": policy.pk}), "has no storage pool on h1")
        self.assertContains(self.client.post(url("backup"), {"vm": both, "schedule": self.policy_of_group.pk}), "Choose a schedule.")
        self.assertRedirects(self.client.post(url("backup"), {"vm": both, "schedule": "new"}), reverse("vmbackups:policy_new") + f"?vm={self.db.pk}&vm={self.web.pk}")
        made = SnapshotPolicy.objects.create(name="S", time=time(2))
        self.assertRedirects(self.client.post(url("snapshots"), {"vm": both, "schedule": made.pk}), reverse("protection") + self.scope)
        self.assertEqual((self.names(made.vms()), SnapshotPolicy.objects.get().owner), (["db", "web"], self.boss))
        StartOrder.objects.create(instance=self.web, place=4)
        self.client.post(url("order"), {"vm": [*both, self.other.pk]})
        self.assertEqual(dict(StartOrder.objects.values_list("instance__name", "place")), {"web": 4, "db": 5, "other": 6})
        for wrong in (url("backup"), url("x") + f"?vm={self.web.pk}", url("order") + "?vm=999"):
            self.assertEqual(self.client.get(wrong).status_code, 404, wrong)
        self.assertContains(self.client.get(reverse("instances:protection", args=[self.other.pk])), reverse("vmbackups:policy_new") + f"?vm={self.other.pk}")
