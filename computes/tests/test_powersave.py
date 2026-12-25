"""Hosts switched off at quiet times: when, which, and that they come back whatever happens."""
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from computes import powersave
from computes.models import Cluster, Compute, PowerSaving
from instances.models import Instance, PowerSchedule
from operations.models import Alert, NotifyTarget, Operation
from operations.utils import words
from vrtManager.util import OperationError

GIB = 1 << 20  # in KiB


def at(day, hour, minute=0):
    """A day of a week that begins on Monday 7 December 2026."""
    return timezone.make_aware(datetime(2026, 12, 7 + day, hour, minute))


class WindowTests(SimpleTestCase):
    def test_a_night_belongs_to_the_day_it_begins_on(self):
        row = PowerSaving(starts="22:00", ends="06:00", weekdays="04")  # Monday and Friday
        self.assertIsNone(powersave.until(row, at(0, 21, 59)))
        self.assertEqual(powersave.until(row, at(0, 22)), at(1, 6))
        self.assertEqual(powersave.until(row, at(1, 5, 59)), at(1, 6))
        self.assertIsNone(powersave.until(row, at(1, 6)))
        self.assertIsNone(powersave.until(row, at(1, 23)))
        self.assertEqual(powersave.until(row, at(5, 3)), at(5, 6))
        self.assertEqual(powersave.until(PowerSaving(starts="12:00", ends="14:00", weekdays="2"), at(2, 13)), at(2, 14))


class SavingTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser("boss")
        self.client.force_login(self.boss)
        self.cluster = Cluster.objects.create(customer="C", datacenter="S", name="lab")
        self.a, self.b = (Compute.objects.create(name=name, hostname=name, login="u", type=2, customer="C", datacenter="S", cluster="lab", bmc_address="192.0.2.9") for name in "ab")
        self.vm = Instance.objects.create(compute=self.a, name="web", uuid="u1")
        NotifyTarget.objects.create(name="mail", kind="email", config={}, events=["host.saving"])
        self.row = PowerSaving.objects.create(cluster=self.cluster, enabled=True, owner=self.boss)
        self.now, self.up, self.loads, self.full = at(0, 22, 5), {self.a.pk, self.b.pk}, {self.a.pk: [2 * GIB, 2], self.b.pk: [8 * GIB, 4]}, None
        proxy = MagicMock()
        proxy.wvm.listAllDomains.return_value = []
        self.proxy = proxy
        for patcher in (patch.object(Compute, "proxy", proxy),
                        patch("computes.powersave.timezone.now", side_effect=lambda: self.now), patch("computes.views.read_hosts"),
                        patch("computes.views.read_fleet", side_effect=self.fleet), patch("computes.patch_rounds.leave", side_effect=lambda host, user: self.leave(host)),
                        patch("computes.jobs.Migrations.validate"), patch("operations.utils.concurrency", return_value=4), patch("computes.hostpower.refuse"),
                        patch("computes.bmc.state", return_value="on"), patch("computes.automation.pressure", side_effect=lambda host, now: self.full)):
            patcher.start()
            self.addCleanup(patcher.stop)
        me = self
        self.enterContext(patch.object(Compute, "status", property(lambda host: host.pk in me.up)))
        self.leave = lambda host: ([(self.vm.pk, self.b.pk)] if host.pk == self.a.pk else [], [])

    def fleet(self, cluster):
        hosts = {host.pk: host for host in Compute.objects.order_by("name")}
        self.vm.refresh_from_db()
        self.vm.info = [1, 2 * GIB, 2 * GIB, 2]
        sizes = {pk: (16 * GIB, 8) for pk in hosts}
        return list(hosts.values()), {pk: host for pk, host in hosts.items() if pk in self.up}, [self.vm], self.loads, dict.fromkeys(hosts, 8 * GIB), sizes

    def go(self, minutes=6):
        powersave.step_all()
        self.now += timedelta(minutes=minutes)
        self.row.refresh_from_db()
        return self.row

    def end(self, kind, state=Operation.SUCCEEDED):
        op = Operation.objects.get(kind=kind, state=Operation.QUEUED)
        Operation.objects.filter(pk=op.pk).update(state=state, finished_at=timezone.now())
        op.claims.all().delete()
        return op

    def asleep(self):
        self.go()
        self.end("host.bulk_migrate")
        self.go()
        self.assertEqual(self.end("host.power").params, {"compute": self.a.pk, "action": "off"})
        self.up.discard(self.a.pk)
        self.go()
        self.assertEqual((self.row.asleep, self.row.step), ([self.a.pk], {}))

    def test_a_night(self):
        self.now = at(0, 21)
        self.go()
        self.assertFalse(Operation.objects.exists())
        self.now = at(0, 22, 5)
        self.asleep()  # the one with less on it
        self.a.refresh_from_db()
        self.assertTrue(self.a.maintenance)
        self.go()
        self.assertFalse(Operation.objects.filter(state=Operation.QUEUED).exists())  # one stays on
        self.now = at(1, 6, 1)
        self.go()
        self.assertEqual(self.end("host.power").params["action"], "on")
        self.up.add(self.a.pk)
        self.assertEqual(self.go().asleep, [])
        self.a.refresh_from_db()
        self.assertFalse(self.a.maintenance)
        self.go()
        self.assertEqual(self.row.step, {})
        self.assertFalse(Alert.objects.exists())

    def test_it_is_switched_on_when_it_is_needed(self):
        self.asleep()
        self.full = "high"
        self.go()
        self.assertEqual(self.end("host.power").params["action"], "on")
        self.assertIn("almost full", words(self.row.status))
        self.up.add(self.a.pk)
        self.go()
        self.full = None
        for _pass in range(3):
            self.go()
        self.assertFalse(Operation.objects.filter(state=Operation.QUEUED).exists())  # not again the same night
        self.now = at(1, 22, 5)
        self.go()
        self.assertTrue(Operation.objects.filter(kind="host.bulk_migrate", state=Operation.QUEUED).exists())

    def test_it_is_switched_on_though_the_feature_was_turned_off_and_again_when_it_failed(self):
        self.asleep()
        PowerSaving.objects.update(enabled=False)
        User.objects.filter(pk=self.boss.pk).update(is_active=False)
        User.objects.create_superuser("other")
        self.go()
        self.assertNotEqual(self.end("host.power", Operation.FAILED).user, self.boss)
        self.go(1)
        self.assertIn("every 15 minutes", words(Alert.objects.get().text))
        self.go(15)
        self.assertFalse(Operation.objects.filter(state=Operation.QUEUED).exists())
        self.go()
        self.assertTrue(Operation.objects.filter(kind="host.power", state=Operation.QUEUED).exists())

    def test_a_host_whose_vms_did_not_all_move_stays_on(self):
        self.go()
        self.end("host.bulk_migrate", Operation.FAILED)
        self.go()
        self.a.refresh_from_db()
        self.assertFalse(self.a.maintenance)
        self.assertEqual((self.row.asleep, self.row.rest_until), ([], at(1, 6)))
        self.assertEqual(Alert.objects.count(), 1)
        self.assertFalse(Operation.objects.filter(kind="host.power").exists())

    def refused(self, *hosts):
        PowerSaving.objects.update(checked_at=None, status=[])
        self.now = at(0, 22, 5)
        self.go()
        self.assertFalse(Operation.objects.exists())
        return words(self.row.status)

    def test_what_keeps_a_host_on(self):
        self.leave = lambda host: ([], [("web", "no")])
        self.assertIn("cannot move: web", self.refused())
        self.leave = lambda host: ([(self.vm.pk, self.b.pk if host.pk == self.a.pk else self.a.pk)], [])
        self.loads = {self.a.pk: [12 * GIB, 2], self.b.pk: [12 * GIB, 2]}
        self.assertIn("too full", self.refused())
        self.loads = {self.a.pk: [GIB, 2], self.b.pk: [GIB, 2]}
        domain = MagicMock()
        domain.name.return_value = "old"
        self.proxy.wvm.listAllDomains.return_value = [domain]
        self.assertIn("shut off now: old", self.refused())
        self.proxy.wvm.listAllDomains.return_value = []
        with patch("computes.bmc.state", side_effect=OperationError("no answer")):
            self.assertIn("no answer", self.refused())
        self.vm.info = None
        Compute.objects.update(bmc_address="")
        self.assertIn("no BMC address", self.refused())
        self.up.discard(self.b.pk)
        self.assertIn("Paused", self.refused())

    def test_a_vm_to_be_started_meanwhile(self):
        PowerSchedule.objects.create(instance=self.vm, owner=self.boss, action="start", due=at(1, 3), uuid="u1")
        fleet = self.fleet(None)
        fleet[2][0].info = [5, 0, 0, 1]
        with self.assertRaises(powersave.No):
            powersave.sleeper(self.row, self.a, [self.b], fleet, at(1, 6))

    def test_the_settings(self):
        page = reverse("balance") + "?site=S&customer=C&cluster=lab"
        self.assertContains(self.client.get(page), 'id="saving-on" checked')
        url, good = reverse("power_saving", args=[self.cluster.pk]), {"enabled": "on", "starts": "23:30", "ends": "05:00", "keep": "1", "day": ["5", "6"]}
        self.client.post(url, good)
        self.row.refresh_from_db()
        self.assertEqual((self.row.starts, self.row.ends, self.row.weekdays), ("23:30", "05:00", "56"))
        for bad in ({"starts": "05:00"}, {"day": []}, {"keep": "0"}, {"ends": "99:00"}):
            self.client.post(url, {**good, "keep": "2", **bad})
            self.row.refresh_from_db()
            self.assertEqual(self.row.keep, 1)
        PowerSaving.objects.update(asleep=[self.a.pk])
        Compute.objects.filter(pk=self.a.pk).update(maintenance_since=timezone.now())
        self.assertContains(self.client.get(page), "Switch the hosts on now")
        self.client.post(url, {"wake": "1"})
        self.go()
        self.assertEqual(Operation.objects.get(kind="host.power").params["action"], "on")
