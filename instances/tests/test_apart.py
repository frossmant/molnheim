from datetime import datetime, time, timedelta, timezone as utc
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import ApiToken
from computes import apart
from computes.apart import Apart
from computes.balance import propose, spread
from computes.models import ApartRule, Cluster, Compute
from instances import attention, snapshot_schedule
from instances.models import HostAlarm, HostSample, Instance, PoolSample, SnapshotPolicy, SnapshotRun, VMSample
from operations import jobs
from operations.models import Operation

GIB = 2**30


class PlanTests(SimpleTestCase):
    sizes = {1: (100, 0), 2: (100, 0), 3: (100, 0)}

    def test_vms_to_keep_apart_are_moved_apart_first_and_never_put_together(self):
        vms = [(10, 1, 10, 1, {2, 3}), (11, 1, 10, 1, {2, 3})]
        room = {1: 80, 2: 60, 3: 90}
        moves, _after = propose({1: (20, 2), 2: (15, 1), 3: (5, 0)}, vms, room, self.sizes, Apart([[10, 11]], {10: 1, 11: 1}))
        self.assertEqual(moves[0], (10, 1, 3))
        # 12 on host 2 is to be kept from 10: the emptiest host, 2, does not get it
        moves, _after = propose({1: (60, 4), 2: (0, 0), 3: (30, 2)}, [(10, 1, 20, 1, {2, 3})], {1: 40, 2: 100, 3: 70}, self.sizes,
                                Apart([[10, 12]], {10: 1, 12: 2}))
        self.assertEqual(moves, [(10, 1, 3)])

    def test_emptying_a_host_puts_them_together_only_when_nothing_else_takes_them(self):
        vms = [(10, 10, 1, True, {2, 3})]
        rule = Apart([[10, 12]], {10: 1, 12: 2})
        moves, _after = spread({2: (0, 0), 3: (50, 0)}, vms, {2: 100, 3: 50}, self.sizes, rule)
        self.assertEqual(moves, {10: 3})
        moves, _after = spread({2: (0, 0), 3: (99, 0)}, vms, {2: 100, 3: 1}, self.sizes, Apart([[10, 12]], {10: 1, 12: 2}))
        self.assertEqual(moves, {10: 2})


class Base(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("a-admin", "a@example.com", "pw")
        self.client.force_login(self.admin)
        self.hosts = [Compute.objects.create(name=f"h{i}", hostname=f"192.0.2.{i}", type=4, login="root",
                                             customer="C", datacenter="S", cluster="K") for i in (1, 2)]
        self.cluster = Cluster.objects.get_or_create(datacenter="S", customer="C", name="K")[0]
        self.vms = [Instance.objects.create(compute=self.hosts[0], name=f"dc{i}", uuid=f"dc{i}") for i in (1, 2)]


class RuleTests(Base):
    def test_a_rule_is_made_shown_when_broken_and_deleted(self):
        url = reverse("keep_apart", args=[self.cluster.pk])
        self.client.post(url, {"name": "DCs", "scope": "instances", "instances": [self.vms[0].pk]})
        self.assertFalse(ApartRule.objects.exists())
        self.client.post(url, {"name": "DCs", "scope": "instances", "instances": [vm.pk for vm in self.vms]})
        rule = ApartRule.objects.get()
        found = apart.broken()
        self.assertEqual([(row["host"], row["vms"]) for row in found], [(self.hosts[0], self.vms)])
        self.assertEqual(apart.neighbours(self.vms[0], self.hosts[0]), ["dc2"])
        self.assertContains(self.client.get(reverse("attention")), 'data-item="together"')
        Instance.objects.filter(pk=self.vms[1].pk).update(compute=self.hosts[1])
        self.assertEqual(apart.broken(), [])
        self.client.post(url, {"rule": rule.pk, "delete": "1"})
        self.assertFalse(ApartRule.objects.exists())

    def test_a_new_vm_joins_the_rule_chosen_with_its_host(self):
        from instances.jobs import join_rule

        rule = self.cluster.apart_rules.create(name="DCs")
        join_rule(self.vms[0], {"apart": str(rule.pk)})
        join_rule(self.vms[1], {})
        self.assertEqual(list(rule.instances.all()), [self.vms[0]])


class SnapshotScheduleTests(Base):
    def setUp(self):
        super().setUp()
        self.policy = SnapshotPolicy.objects.create(name="nightly", time=time(0, 0), keep=2, owner=self.admin)
        self.policy.instances.add(self.vms[0])
        SnapshotPolicy.objects.update(created_at=timezone.now() - timedelta(days=30))
        self.now = datetime.combine(timezone.localdate(), time(1, 0), tzinfo=timezone.get_default_timezone()).astimezone(utc.utc)

    def run_now(self, **submit):
        """A pass, its hosts' work done in it."""
        class Now:
            @staticmethod
            def submit(work, *args):
                work(*args)
                return type("Done", (), {"done": lambda self: True})()

        with patch.object(snapshot_schedule, "_pool", Now), patch.object(snapshot_schedule, "close_old_connections"), \
                patch.object(jobs, "submit", **submit) as call:
            snapshot_schedule.run(self.now)
        return call

    def job(self, state):
        return Operation.objects.create(kind="snapshot.create", user=self.admin, username="a", submission_key=f"k{Operation.objects.count():09}",
                                        resource="r", resource_label="r", params={}, state=state)

    def test_a_vm_is_snapshotted_once_a_day_on_the_chosen_days(self):
        SnapshotRun.objects.create(policy=self.policy, instance=self.vms[0], day=timezone.localdate() - timedelta(days=1),
                                   name="old", state=SnapshotRun.FAILED)
        op = self.job(Operation.QUEUED)
        call = self.run_now(return_value=op)
        kind, user, raw, _key = call.call_args.args
        self.assertEqual((kind, user, raw["external"], raw["instance"]), ("snapshot.create", self.admin, True, self.vms[0].pk))
        self.run_now(side_effect=AssertionError)
        Operation.objects.update(state=Operation.SUCCEEDED)
        snapshot_schedule.settle()
        row = SnapshotRun.objects.get(day=timezone.localdate())
        self.assertEqual((row.state, row.name), (SnapshotRun.TAKEN, raw["name"]))
        SnapshotRun.objects.all().delete()
        SnapshotPolicy.objects.update(weekdays="")
        self.run_now(side_effect=AssertionError)

    def test_a_refusal_and_a_missed_time_are_recorded(self):
        from django.core.exceptions import PermissionDenied

        self.run_now(side_effect=PermissionDenied("no"))
        self.assertEqual(set(SnapshotRun.objects.values_list("state", flat=True)), {SnapshotRun.FAILED, SnapshotRun.SKIPPED})

    def test_the_oldest_beyond_those_kept_is_deleted(self):
        today = timezone.localdate()
        for i in range(4):
            SnapshotRun.objects.create(policy=self.policy, instance=self.vms[0], day=today - timedelta(days=i), name=f"s{i}",
                                       state=SnapshotRun.TAKEN)
        with patch.object(Instance, "proxy") as proxy:
            proxy.instance.snapshotListNames.return_value = ["s3", "mine"]
            call = self.run_now()
            self.assertEqual(call.call_args.args[0], "snapshot.delete")
            self.assertEqual(call.call_args.args[2], {"instance": self.vms[0].pk, "name": "s3"})
            proxy.instance.snapshotListNames.return_value = ["mine"]
            self.run_now(side_effect=AssertionError)
        self.assertEqual(SnapshotRun.objects.get(name="s3").state, SnapshotRun.DELETED)

    def test_the_pages(self):
        form = {"name": "weekly", "scope": "instances", "instances": [self.vms[0].pk], "time": "03:00", "weekdays": ["6", "0"], "keep": 3, "enabled": "on"}
        self.assertEqual(self.client.post(reverse("instances:snapshot_schedule_new"), {**form, "keep": 0}).status_code, 200)
        self.client.post(reverse("instances:snapshot_schedule_new"), form)
        made = SnapshotPolicy.objects.get(name="weekly")
        self.assertEqual((made.weekdays, made.owner), ("06", self.admin))
        self.assertContains(self.client.get(reverse("instances:snapshot_schedules")), "Monday, Sunday")
        self.assertContains(self.client.get(reverse("instances:snapshot_schedule", args=[made.pk])), "weekly")
        self.client.post(reverse("instances:snapshot_schedule", args=[made.pk]), {"delete": "1"})
        self.assertFalse(SnapshotPolicy.objects.filter(name="weekly").exists())


class MetricsTests(Base):
    def test_prometheus_reads_with_a_token(self):
        HostSample.objects.create(compute=self.hosts[0], online=True, cpu=12)
        VMSample.objects.create(instance=self.vms[0], at=timezone.now(), cpu=3.5)
        PoolSample.objects.create(compute=self.hosts[0], name='po"ol', day=timezone.localdate(), capacity=GIB, used=5)
        HostAlarm.objects.create(compute=self.hosts[0], condition="x", detail="x", observed_at=timezone.now())
        self.client.logout()
        self.assertEqual(self.client.get("/metrics").status_code, 401)
        user = get_user_model().objects.create_user("prom")
        _token, secret = ApiToken.objects.create(user=user)
        ask = {"HTTP_AUTHORIZATION": f"Bearer {secret}"}
        answer = self.client.get("/metrics", **ask)
        self.assertEqual(answer.status_code, 403, answer.content)
        user.user_permissions.add(Permission.objects.get(codename="monitor_hosts"))
        text = self.client.get("/metrics", **ask).content.decode()
        self.assertIn('molnheim_host_up{host="h1",cluster="K"} 1\n', text)
        self.assertIn('molnheim_pool_capacity_bytes{host="h1",pool="po\\"ol"} 1073741824\n', text)
        self.assertIn('molnheim_host_alarms{host="h1",acknowledged="false"} 1', text)
        self.assertNotIn("dc1", text)  # none of its VMs

        _token, secret = ApiToken.objects.create(user=self.admin)
        text = self.client.get("/metrics", HTTP_AUTHORIZATION=f"Token {secret}").content.decode()
        self.assertIn('molnheim_vm_cpu_percent{vm="dc1",uuid="dc1",host="h1"} 3.5\n', text)
        self.assertIn('molnheim_vm_running{vm="dc2",uuid="dc2",host="h1"} 0\n', text)
        self.assertEqual(attention.broken(), [])


class NewVMTests(Base):
    def test_a_host_without_a_vm_of_the_rule_is_recommended(self):
        def read(hosts):
            for host in hosts:
                host.status, host.ram_usage = True, {"percent": 10}
                host.shown_capacity = {"memory": 64 * GIB, "cpus": 8, "assigned": {"running": GIB * (1 + self.hosts.index(host))}, "vcpus": {"running": 1}}

        rule = self.cluster.apart_rules.create(name="DCs")
        rule.instances.add(self.vms[0])
        ask = {"new": "1", "site": "S", "customer": "C", "cluster": "K"}
        with patch("computes.views.read_hosts", side_effect=read):
            self.assertEqual(self.client.get(reverse("instances:index"), ask).context["preferred"], self.hosts[0].pk)
            page = self.client.get(reverse("instances:index"), {**ask, "apart": rule.pk})
            self.assertEqual((page.context["rule"], page.context["preferred"]), (rule, self.hosts[1].pk))
            self.assertContains(page, "Not what the rule wants")
            self.assertContains(page, f"apart={rule.pk}")
            rule.instances.add(Instance.objects.create(compute=self.hosts[1], name="dc3", uuid="dc3"))
            page = self.client.get(reverse("instances:index"), {**ask, "apart": rule.pk})
            self.assertEqual(page.context["preferred"], self.hosts[0].pk)  # each has one: as without a rule
