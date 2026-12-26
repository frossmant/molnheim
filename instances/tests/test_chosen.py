import json
from datetime import time, timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from computes import cover, powersave
from computes.models import Cluster, Compute, PowerGroup
from instances import chosen
from instances.models import Instance, PowerSchedule, SnapshotPolicy
from power.models import StartOrder
from vmbackups.models import BackupPolicy, BackupTarget


class ChosenTests(TestCase):
    """Which VMs a schedule or a power saving group is for, and what the pages tell of it."""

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

    def test_a_power_saving_group_by_vm_group(self):
        url = reverse("power_group", args=[self.cluster.pk])
        data = {"name": "Nights", "enabled": "on", "starts": "22:00", "ends": "06:00", "day": ["0"]}
        hand = PowerGroup.objects.create(cluster=self.cluster, name="Hand")
        Instance.objects.filter(pk=self.db.pk).update(power_group=hand)
        PowerSchedule.objects.create(instance=self.web, owner=self.boss, action="shutdown", due=timezone.now() + timedelta(hours=1), daily=True, uuid="web")
        page = self.client.get(reverse("power_groups") + self.scope)
        self.assertContains(page, "own-schedules")
        self.assertRedirects(self.client.post(url, {**data, "scope": "group", "vm_groups": [json.dumps(self.shop[0])]}), powersave.address(self.cluster))
        group = PowerGroup.objects.get(name="Nights")
        self.assertEqual(self.names(group.vms.all()), ["web"])  # the other stays where it was put by hand
        self.assertFalse(PowerSchedule.objects.exists())  # it is replaced
        Instance.objects.filter(pk=self.web.pk).update(vm_group="")
        Instance.objects.filter(pk=self.db.pk).update(power_group=None)
        powersave.sync()
        self.assertEqual(self.names(group.vms.all()), ["db"])
        self.assertContains(self.client.get(reverse("power_groups") + self.scope), "VM groups: Shop")
        for vm, key in ((self.web, group.pk), (self.db, "")):  # it chooses its VMs itself
            self.client.post(reverse("instances:set_power_group", args=[vm.pk]), {"power_group": key})
        self.assertEqual(self.names(group.vms.all()), ["db"])
        self.client.post(reverse("instances:set_power_group", args=[self.db.pk]), {"power_group": hand.pk})
        powersave.sync()
        self.assertEqual(self.names(group.vms.all()), [])

    def test_only_restarts_repeat_every_day(self):
        due = (timezone.now() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
        for power, daily, made in (("shutdown", True, 0), ("shutdown", False, 1), ("restart", True, 2)):
            self.client.post(reverse("instances:manage", args=[self.web.pk]), {"action": "schedule", "power": power, "due": due, **({"daily": "on"} if daily else {})})
            self.assertEqual(PowerSchedule.objects.count(), made, (power, daily))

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
        self.assertEqual([vms["web"].cover[key][0] for key in ("backup", "snapshots", "redundancy", "order", "power")], ["look", "none", "none", "good", "none"])
        self.assertEqual((vms["other"].cover["backup"][0], vms["other"].gaps), ("bad", ["backup"]))
        page = self.client.get(reverse("protection") + self.scope + "&show=order")
        self.assertEqual(self.names(vm for vm, _parts in page.context["rows"]), ["db", "other"])
        self.assertContains(self.client.get(reverse("instances:protection", args=[self.web.pk])), "Number 4")
