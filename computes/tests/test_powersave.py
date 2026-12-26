"""Hosts switched off at quiet times: when, which, and that they come back whatever happens."""
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from computes import powersave
from computes.models import Cluster, Compute, HostRest, PowerGroup, PowerSaving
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
        row = PowerGroup(starts="22:00", ends="06:00", weekdays="04")  # Monday and Friday
        self.assertIsNone(powersave.until(row, at(0, 21, 59)))
        self.assertEqual(powersave.until(row, at(0, 22)), at(1, 6))
        self.assertEqual(powersave.until(row, at(1, 5, 59)), at(1, 6))
        self.assertIsNone(powersave.until(row, at(1, 6)))
        self.assertIsNone(powersave.until(row, at(1, 23)))
        self.assertEqual(powersave.until(row, at(5, 3)), at(5, 6))
        self.assertEqual(powersave.until(PowerGroup(starts="12:00", ends="14:00", weekdays="2"), at(2, 13)), at(2, 14))


class SavingTests(TestCase):
    def setUp(self):
        self.boss = User.objects.create_superuser("boss")
        self.client.force_login(self.boss)
        self.cluster = Cluster.objects.create(customer="C", datacenter="S", name="lab")
        self.a, self.b = (Compute.objects.create(name=name, hostname=name, login="u", type=2, customer="C", datacenter="S", cluster="lab", bmc_address="192.0.2.9") for name in "ab")
        self.vm = Instance.objects.create(compute=self.a, name="web", uuid="u1")
        NotifyTarget.objects.create(name="mail", kind="email", config={}, events=["host.saving"])
        self.row = PowerSaving.objects.create(cluster=self.cluster, owner=self.boss)
        self.group = PowerGroup.objects.create(cluster=self.cluster, name="Nights", everyone=True, owner=self.boss)
        self.now, self.up, self.loads, self.full = at(0, 22, 5), {self.a.pk, self.b.pk}, {self.a.pk: [2 * GIB, 2], self.b.pk: [8 * GIB, 4]}, None
        proxy = MagicMock()
        proxy.wvm.listAllDomains.return_value = []
        self.proxy = proxy
        for patcher in (patch.object(Compute, "proxy", proxy),
                        patch("computes.powersave.timezone.now", side_effect=lambda: self.now), patch("computes.views.read_hosts", side_effect=self.read),
                        patch("computes.views.read_fleet", side_effect=self.fleet), patch("computes.patch_rounds.leave", side_effect=lambda host, user: self.leave(host)),
                        patch("computes.jobs.Migrations.validate"), patch("operations.utils.concurrency", return_value=4), patch("computes.hostpower.refuse"),
                        patch("computes.bmc.state", return_value="on"), patch("computes.automation.pressure", side_effect=lambda host, now: self.full)):
            patcher.start()
            self.addCleanup(patcher.stop)
        me = self
        self.enterContext(patch.object(Compute, "status", property(lambda host: host.pk in me.up)))
        self.leave = lambda host: ([(self.vm.pk, self.b.pk)] if host.pk == self.a.pk else [], [])

    @staticmethod
    def read(hosts, attention=False):
        for host in hosts:
            host.read_uuid = host.shown_capacity = host.shown_needs = host.attention = host.needs = None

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
        PowerGroup.objects.update(enabled=False)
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

    def test_a_dr_site_stays_on(self):
        self.loads = {self.a.pk: [0, 0], self.b.pk: [GIB, 2]}
        self.cluster.redundancy = [{"name": "Main", "mode": "standby", "same": False, "both": False, "sides": [{"hosts": [self.b.pk]}, {"hosts": [0]}, {"hosts": [self.a.pk]}]}]
        self.cluster.save()
        self.go()
        self.assertFalse(Operation.objects.exists())  # neither it nor the only one besides it

    def test_a_vm_to_be_started_meanwhile(self):
        PowerSchedule.objects.create(instance=self.vm, owner=self.boss, action="start", due=at(1, 3), uuid="u1")
        fleet = self.fleet(None)
        fleet[2][0].info = [5, 0, 0, 1]
        with self.assertRaises(powersave.No):
            powersave.sleeper(self.row, self.a, [self.b], fleet, powersave.Quiet(self.cluster, self.now))

    def test_a_sleeping_host_is_no_fault(self):
        self.asleep()
        Compute.objects.filter(pk=self.a.pk).update(off_since=self.now)
        host = Compute.objects.get(pk=self.a.pk)
        self.assertEqual(host.off_text, "Off to save power, until 06:00")
        page = self.client.get(reverse("computes") + "?site=S&customer=C&cluster=lab")
        self.assertContains(page, "Off to save power, until 06:00")
        self.assertNotContains(page, "table-warning")
        self.assertNotContains(page, "Maintenance requested")
        self.assertNotContains(self.client.get(reverse("overview", args=[host.pk])), "cannot reach this host")
        PowerSaving.objects.update(asleep=[])
        self.assertEqual(str(Compute.objects.get(pk=self.a.pk).off_text), "Switched off")
        self.assertIsNone(Compute.objects.get(pk=self.b.pk).off_text)

    def test_the_week_shows_it(self):
        from instances.models import VMSample
        from operations.week import meet, planned
        idle = Instance.objects.create(compute=self.b, name="off", uuid="u2")
        VMSample.objects.create(instance=self.vm, at=self.now, cpu=1)
        days = [at(0, 0).date() + timedelta(days=number) for number in range(7)]
        PowerGroup.objects.update(weekdays="01")
        rows = [row for row in planned(at(0, 0), days) if row["kind"] == "saving"]
        self.assertEqual([(row["start"], row["end"], row["vms"]) for row in rows], [(at(0, 22), at(1, 6), {idle.pk}), (at(1, 22), at(2, 6), {idle.pk})])
        backup = {"title": "Nightly", "start": at(0, 23), "end": at(1, 0), "vms": {idle.pk, self.vm.pk}, "target": 1}
        meet([rows[0], backup])
        self.assertEqual(backup["clash"], ["Power saving"])
        self.assertContains(self.client.get(reverse("operations:week")), "week-saving")

    def test_what_it_saves(self):
        from instances.models import HostSample
        for watts in (100, 140):
            HostSample.objects.create(compute=self.a, at=self.now - timedelta(hours=1), online=True, hardware={"readings": [
                {"unit": "W", "value": watts}, {"unit": "W", "value": 40}, {"unit": "°C", "value": 300}]})
        self.asleep()
        rest = HostRest.objects.get()
        self.assertEqual((rest.watts, rest.ended), (120, None))
        self.now = at(1, 6, 1)
        self.go()
        self.end("host.power")
        self.up.add(self.a.pk)
        self.go()
        self.assertIsNotNone(HostRest.objects.get().ended)
        HostRest.objects.update(began=at(0, 22), ended=at(1, 6))
        HostRest.objects.create(compute=self.b, began=at(0, 22), ended=at(1, 8))
        self.row.kwh_price = 2
        self.assertEqual(powersave.saved(self.row, [self.a, self.b], at(0, 0)), {"hours": 18, "kwh": 1, "cost": 1.92, "known": False})
        self.row.watts = 50
        self.assertEqual(powersave.saved(self.row, [self.a, self.b], at(1, 0)), {"hours": 14, "kwh": 1, "cost": 2.24, "known": True})

    def test_a_vm_in_no_group_keeps_its_host_on(self):
        PowerGroup.objects.update(everyone=False)
        self.loads[self.b.pk] = [0, 0]
        self.go(0)  # b has nothing on it, and is off as long as the group is quiet
        self.go(0)
        self.assertEqual(Operation.objects.get().params, {"compute": self.b.pk, "action": "off"})
        PowerSaving.objects.update(step={}, checked_at=None, status=[])
        Operation.objects.all().delete()
        with self.assertRaises(powersave.No) as refused:
            powersave.sleeper(self.row, self.a, [self.b], self.fleet(None), powersave.Quiet(self.cluster, self.now))
        self.assertIn("no quiet time now: web", words(refused.exception.message))
        Instance.objects.update(power_group=self.group)
        self.assertEqual(powersave.sleeper(self.row, self.a, [self.b], self.fleet(None), powersave.Quiet(self.cluster, self.now)), [(self.vm.pk, self.b.pk)])
        self.now = at(1, 4, 31)  # it is over too soon
        with self.assertRaises(powersave.No):
            powersave.sleeper(self.row, self.a, [self.b], self.fleet(None), powersave.Quiet(self.cluster, self.now))

    def test_a_host_is_off_as_long_as_its_own_vms_are_quiet(self):
        """Another group's night goes on: the host is switched on for the VM that belongs on it."""
        PowerGroup.objects.create(cluster=self.cluster, name="Long", owner=self.boss, ends="10:00")
        with patch("computes.jobs.brought_away", side_effect=lambda host: [(self.vm.pk, self.b.pk)] if host.pk == self.a.pk else []):
            self.asleep()
            quiet = powersave.Quiet(self.cluster, self.now)
            self.a.refresh_from_db()
            self.assertEqual((powersave.belongs(self.a, quiet), quiet.last), (at(1, 6), at(1, 10)))
            self.now = at(1, 6, 1)
            self.go()
            self.assertEqual(self.end("host.power").params["action"], "on")

    def test_vms_are_shut_down_and_started_again(self):
        PowerGroup.objects.update(action="off", everyone=False)
        self.group.refresh_from_db()
        other, still = (Instance.objects.create(compute=self.b, name=name, uuid=name, power_group=self.group) for name in ("test", "idle"))
        Instance.objects.filter(pk=self.vm.pk).update(power_group=self.group)
        on = {self.vm.uuid: 1, "test": 1, "idle": 5}
        self.enterContext(patch.object(Instance, "proxy", property(lambda vm: MagicMock(**{"get_status.return_value": on[vm.uuid]}))))
        self.enterContext(patch("instances.views.get_instance", side_effect=lambda user, pk, **more: Instance.objects.get(pk=pk)))

        def jobs_of(kind):
            found = {op.params["instance"] for op in Operation.objects.filter(kind=kind, state=Operation.QUEUED)}
            for op in Operation.objects.filter(kind=kind, state=Operation.QUEUED):
                Operation.objects.filter(pk=op.pk).update(state=Operation.SUCCEEDED, finished_at=self.now)
                op.claims.all().delete()
            return found

        PowerSaving.objects.update(enabled=False)
        self.go(1)
        self.assertEqual(jobs_of("instance.shutdown"), {self.vm.pk, other.pk})  # not the one that was off
        on[self.vm.uuid] = on["test"] = 5
        self.go(30)
        self.assertEqual(jobs_of("instance.shutdown"), set())
        self.assertEqual(powersave.shut(self.vm), (self.group, at(1, 6)))
        self.assertContains(self.client.get(reverse("power_groups") + "?site=S&customer=C&cluster=lab"), "shut down</span>")
        on["test"] = 1  # by hand
        self.go()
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
        self.assertFalse(Alert.objects.exists())
        # a guest that does not listen is told, and one whose group is deleted is started at once
        self.now = at(1, 22, 5)
        self.go(1)
        jobs_of("instance.shutdown")
        on[self.vm.uuid] = 5
        self.go(30)
        self.go(1)
        self.assertIn("runs on", words(Alert.objects.get().text))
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
        good = {"name": "Tests", "action": "off", "enabled": "on", "starts": "23:30", "ends": "05:00", "day": ["5", "6"], "vms": "chosen", "vm": [self.vm.pk]}
        self.client.post(url, good)
        made = PowerGroup.objects.get(name="Tests")
        self.vm.refresh_from_db()
        self.assertEqual((made.starts, made.ends, made.weekdays, made.owner, self.vm.power_group), ("23:30", "05:00", "56", self.boss, made))
        self.assertContains(self.client.get(page), "23:30–05:00")
        for bad in ({"starts": "05:00"}, {"day": []}, {"ends": "99:00"}, {"name": " "}, {"name": "nights"}, {"action": "x"}, {"action": "move", "vms": "all"}):
            with self.subTest(bad=bad):
                self.assertContains(self.client.post(f"{url}?group={made.pk}", {**good, "vm": [], **bad}), "alert-danger")
        self.client.post(f"{url}?group={made.pk}", {**good, "vm": []})
        self.vm.refresh_from_db()
        self.assertIsNone(self.vm.power_group)
        self.client.post(reverse("instances:set_power_group", args=[self.vm.pk]), {"power_group": made.pk})
        self.vm.refresh_from_db()
        self.assertEqual(self.vm.power_group, made)
        url = reverse("power_saving", args=[self.cluster.pk])
        self.client.post(url, {"enabled": "on", "keep": "2", "watts": "80"})
        self.client.post(url, {"enabled": "on", "keep": "0"})
        self.row.refresh_from_db()
        self.assertEqual((self.row.keep, self.row.watts), (2, 80))
        PowerSaving.objects.update(asleep=[self.a.pk])
        Compute.objects.filter(pk=self.a.pk).update(maintenance_since=timezone.now())
        self.assertContains(self.client.get(page), "Switch the hosts on now")
        self.client.post(url, {"wake": "1"})
        self.go()
        self.assertEqual(Operation.objects.get(kind="host.power").params["action"], "on")
