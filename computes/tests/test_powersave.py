"""VMs that are shut down at the quiet time of their group, and started again."""
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from computes import powersave
from computes.models import Cluster, Compute, PowerGroup
from instances.models import Instance
from operations.models import Alert, NotifyTarget, Operation
from operations.utils import words


def at(day, hour, minute=0):
    """A day of a week that begins on Monday 7 December 2026."""
    return timezone.make_aware(datetime(2026, 12, 7 + day, hour, minute))


class WindowTests(SimpleTestCase):
    def test_a_night_belongs_to_the_day_it_begins_on(self):
        row = PowerGroup(starts="22:00", ends="06:00", weekdays="04")  # Monday and Friday
        self.assertIsNone(powersave.until(row, at(0, 21, 59)))
        self.assertEqual(powersave.until(row, at(0, 22)), at(1, 6))
        self.assertEqual(powersave.until(row, at(1, 5, 59)), at(1, 6))
        self.assertIsNone(powersave.until(row, at(1, 6)))
        self.assertIsNone(powersave.until(row, at(1, 23)))
        self.assertEqual(powersave.until(row, at(5, 3)), at(5, 6))
        self.assertEqual(powersave.until(PowerGroup(starts="12:00", ends="14:00", weekdays="2"), at(2, 13)), at(2, 14))


class GroupTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser("boss")
        self.client.force_login(self.boss)
        self.cluster = Cluster.objects.create(customer="C", datacenter="S", name="lab")
        self.a, self.b = (Compute.objects.create(name=name, hostname=name, login="u", type=2, customer="C", datacenter="S", cluster="lab") for name in "ab")
        NotifyTarget.objects.create(name="mail", kind="email", config={}, events=["host.saving"])
        self.group = PowerGroup.objects.create(cluster=self.cluster, name="Nights", owner=self.boss)
        self.vm = Instance.objects.create(compute=self.a, name="web", uuid="u1", power_group=self.group)
        self.now = at(0, 22, 5)
        self.enterContext(patch("computes.powersave.timezone.now", side_effect=lambda: self.now))
        self.enterContext(patch.object(Compute, "status", property(lambda host: True)))

    def go(self, minutes):
        powersave.step_all()
        self.now += timedelta(minutes=minutes)

    def test_vms_are_shut_down_and_started_again(self):
        other, still = (Instance.objects.create(compute=self.b, name=name, uuid=name, power_group=self.group) for name in ("test", "idle"))
        Instance.objects.create(compute=self.b, name="free", uuid="free")
        on = {self.vm.uuid: 1, "test": 1, "idle": 5, "free": 1}
        self.enterContext(patch.object(Instance, "proxy", property(lambda vm: MagicMock(**{"get_status.return_value": on[vm.uuid]}))))
        self.enterContext(patch("instances.views.get_instance", side_effect=lambda user, pk, **more: Instance.objects.get(pk=pk)))

        def jobs_of(kind):
            found = {op.params["instance"] for op in Operation.objects.filter(kind=kind, state=Operation.QUEUED)}
            for op in Operation.objects.filter(kind=kind, state=Operation.QUEUED):
                Operation.objects.filter(pk=op.pk).update(state=Operation.SUCCEEDED, finished_at=self.now)
                op.claims.all().delete()
            return found

        self.go(1)
        self.assertEqual(jobs_of("instance.shutdown"), {self.vm.pk, other.pk})  # not the one that was off
        on[self.vm.uuid] = on["test"] = 5
        self.go(30)
        self.assertEqual(jobs_of("instance.shutdown"), set())
        self.assertEqual(powersave.closing([self.vm])[self.vm.pk], (self.group, at(1, 6)))
        self.assertContains(self.client.get(reverse("power_groups") + "?site=S&customer=C&cluster=lab"), "shut down</span>")
        page = reverse("power_groups") + "?site=S&customer=C&cluster=lab"
        self.assertContains(self.client.get(page), "2 of 2 shut down now")
        self.assertContains(self.client.get(page), "1 was already off")
        on["test"] = 1  # by hand
        self.go(6)
        self.assertContains(self.client.get(page), "1 of 2 shut down now")
        self.now = at(1, 6, 1)
        Compute.objects.filter(pk=self.a.pk).update(maintenance_since=self.now)
        self.go(1)
        self.assertEqual(jobs_of("instance.start"), set())  # its host is not back yet
        Compute.objects.update(maintenance_since=None)
        self.go(1)
        self.assertEqual(jobs_of("instance.start"), {self.vm.pk})
        on[self.vm.uuid] = 1
        self.go(1)
        self.group.refresh_from_db()
        self.assertEqual(self.group.resting["vms"], {})
        self.assertContains(self.client.get(page), "2 of 2 shut down, 1 started again")
        self.assertContains(self.client.get(page), "was started by hand")
        self.assertFalse(Alert.objects.exists())
        # a guest that does not listen is told, and one whose group is deleted is started at once
        self.now = at(1, 22, 5)
        self.go(1)
        jobs_of("instance.shutdown")
        on[self.vm.uuid] = 5
        self.go(30)
        self.go(1)
        self.assertIn("runs on", words(Alert.objects.get().text))
        self.group.refresh_from_db()
        self.assertEqual(set(self.group.resting["night"].values()), {"off", "stayed", "idle"})
        self.client.post(reverse("power_group", args=[self.cluster.pk]) + f"?group={self.group.pk}", {"delete": "1"})
        self.assertFalse(Instance.objects.exclude(power_group=None).exists())
        self.go(1)
        self.assertEqual(jobs_of("instance.start"), {self.vm.pk})
        on[self.vm.uuid] = 1
        self.go(1)
        self.assertFalse(PowerGroup.objects.exists())

    def test_the_settings(self):
        page = reverse("power_groups") + "?site=S&customer=C&cluster=lab"
        url = reverse("power_group", args=[self.cluster.pk])
        good = {"name": "Tests", "enabled": "on", "starts": "23:30", "ends": "05:00", "day": ["5", "6"], "scope": "instances", "vm": [self.vm.pk]}
        self.client.post(url, good)
        made = PowerGroup.objects.get(name="Tests")
        self.vm.refresh_from_db()
        self.assertEqual((made.starts, made.ends, made.weekdays, made.owner, self.vm.power_group), ("23:30", "05:00", "56", self.boss, made))
        self.assertContains(self.client.get(page), "23:30–05:00")
        for bad in ({"starts": "05:00"}, {"day": []}, {"ends": "99:00"}, {"name": " "}, {"name": "nights"}):
            with self.subTest(bad=bad):
                self.assertContains(self.client.post(f"{url}?group={made.pk}", {**good, "vm": [], **bad}), "alert-danger")
        self.client.post(f"{url}?group={made.pk}", {**good, "vm": []})
        self.vm.refresh_from_db()
        self.assertIsNone(self.vm.power_group)
        self.client.post(reverse("instances:set_power_group", args=[self.vm.pk]), {"power_group": made.pk})
        self.vm.refresh_from_db()
        self.assertEqual(self.vm.power_group, made)
        fresh = Instance.objects.create(compute=self.b, name="new", uuid="new")
        elsewhere = PowerGroup.objects.create(cluster=Cluster.objects.create(name="other", datacenter="S", customer="C"), name="Theirs")
        for key, group in ((elsewhere.pk, None), ("x", None), ("", None), (str(made.pk), made)):
            powersave.join(fresh, key)
            fresh.refresh_from_db()
            self.assertEqual(fresh.power_group, group)

    def test_the_week_shows_it(self):
        from operations.week import meet, planned

        days = [at(0, 0).date() + timedelta(days=number) for number in range(7)]
        PowerGroup.objects.update(weekdays="01")
        rows = [row for row in planned(at(0, 0), days) if row["kind"] == "saving"]
        self.assertEqual([(row["start"], row["end"], row["vms"]) for row in rows], [(at(0, 22), at(1, 6), {self.vm.pk}), (at(1, 22), at(2, 6), {self.vm.pk})])
        backup = {"title": "Nightly", "start": at(0, 23), "end": at(1, 0), "vms": {self.vm.pk}, "target": 1}
        meet([rows[0], backup])
        self.assertEqual(backup["clash"], ["Power saving"])
        self.assertContains(self.client.get(reverse("operations:week")), "week-saving")

    def test_it_is_seen_in_the_list_and_the_tree(self):
        PowerGroup.objects.update(resting={"until": "", "at": self.now.isoformat(), "vms": {"u1": {"is": "off", "tries": 0, "op": ""}}})
        with patch("computes.views.read_hosts"), patch("instances.utils.host_domain_states", return_value={self.a.pk: {}, self.b.pk: {}}):
            told = self.client.get(reverse("instances:states"), {"inventory": "1"}).json()["rests"]
        self.assertEqual(told, {f"{self.a.pk}:u1": "Power saving until 06:00"})
        page = self.client.get(reverse("power_groups") + "?site=S&customer=C&cluster=lab")
        self.assertContains(page, 'title="Power saving until 06:00"')

    def test_a_vm_of_another_cluster(self):
        self.assertEqual(powersave.astray(), [])
        away = Compute.objects.create(name="far", hostname="far", login="u", type=2, customer="C", datacenter="S", cluster="other")
        Instance.objects.filter(pk=self.vm.pk).update(compute=away)
        self.assertEqual([vm.name for vm in powersave.astray()], ["web"])
        self.assertContains(self.client.get(reverse("attention")), "is of the cluster lab, so it is not shut down here")
        url = reverse("instances:set_power_group", args=[self.vm.pk])
        for sent, kept in ((str(self.group.pk), self.group.pk), ("", None)):
            self.client.post(url, {"power_group": sent})
            self.vm.refresh_from_db()
            self.assertEqual(self.vm.power_group_id, kept)
