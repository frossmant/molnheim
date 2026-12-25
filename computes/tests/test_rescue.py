"""What high availability does by itself: the room it keeps, a lost host's VMs started elsewhere, and a crashed VM started again."""
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from computes import bmc, elsewhere, focus, lost, rescue, spare
from computes.apart import Apart, broken, neighbours
from computes.failover import Where
from computes.models import Cluster, Compute
from instances import restart_copy
from instances.models import HostSample, Instance, SavedConfig
from instances.jobs import refuse_place
from operations.jobs import get_kind
from operations.models import Operation
from power.models import HostPower, StartOrder
from vrtManager.util import OperationError

GIB = 1 << 20  # KiB
XML = "<domain><memory>{}</memory><devices><disk type='file' device='disk'><source file='/nfs/{}.qcow2'/></disk></devices></domain>"


class Fixture(TestCase):
    def setUp(self):
        self.boss = get_user_model().objects.create_superuser("rescuer")
        self.client.force_login(self.boss)
        self.a, self.b, self.c = (Compute.objects.create(name=name, hostname=name, login="root", type=2, cluster="lab", bmc_address=f"192.0.2.{n}")
                                  for n, name in enumerate(("kvm1", "kvm2", "kvm3"), 1))
        self.cluster = Cluster.of(self.a)
        Cluster.objects.filter(pk=self.cluster.pk).update(goal=Cluster.ALL, lost_after=3, on_crash=Cluster.AWAY)
        self.vms = {name: self.vm(name, self.a, 4) for name in ("web", "db")}
        self.down, self.guests, self.size = set(), {self.a.pk: {"web": 4, "db": 4}}, 16
        me = self
        self.enterContext(patch.object(Compute, "status", property(lambda host: host.pk not in me.down)))
        self.enterContext(patch.object(Compute, "connection", property(lambda host: me.connection(host.pk))))

    def vm(self, name, host, memory):
        vm = Instance.objects.create(name=name, uuid=f"u-{name}", compute=host)
        SavedConfig.objects.create(instance=vm, digest="x", xml=XML.format(memory * GIB, name))
        return vm

    def domain(self, name, memory):
        return MagicMock(**{"UUIDString.return_value": f"u-{name}", "info.return_value": [1, memory * GIB, memory * GIB, 2], "XMLDesc.return_value": XML.format(memory * GIB, name)})

    def connection(self, pk):
        return MagicMock(**{"getInfo.return_value": ["x86_64", self.size << 10, 8], "listAllDomains.return_value": [self.domain(*row) for row in self.guests.get(pk, {}).items()]})


class SpareTests(Fixture):
    def test_fitting(self):
        def fit(needs, rooms):
            return spare.fit([(need, set(range(len(rooms)))) for need in needs], dict(enumerate(rooms)))
        self.assertTrue(fit([4, 4, 2], [6, 4]))
        self.assertTrue(fit([6, 3, 3], [6, 7]))
        self.assertFalse(fit([4, 4, 3], [6, 4]))
        self.assertTrue(fit([], []))
        self.assertFalse(fit([1], []))
        self.assertTrue(spare.fit([(5, {1, 2}), (3, {1})], {1: 5, 2: 5}))
        self.assertFalse(spare.fit([(5, {1}), (3, {1})], {1: 5, 2: 5}))

    def start(self, name, memory, host=None):
        spare.refuse_start(host or self.b, self.domain(name, memory))

    def test_a_start_that_would_take_the_room(self):
        self.start("small", 4)
        self.guests[self.c.pk] = {"full": 8}
        self.start("small", 4)
        with self.assertRaises(OperationError) as refused:
            self.start("large", 12)
        self.assertEqual(refused.exception.values["host"], "kvm2")
        self.assertIn("kvm3", refused.exception.values["names"])
        self.start("web", 4, self.a)  # it runs there already: a restart takes no more
        self.guests[self.c.pk] = {"full": 14}
        with self.assertRaises(OperationError):
            self.start("small", 4)
        Instance.objects.create(name="full", uuid="u-full", compute=self.c, remote_restart=False)
        self.start("small", 4)
        Cluster.objects.update(goal=Cluster.FULL)
        self.start("large", 15)

    def test_nothing_is_refused_while_a_host_is_away(self):
        self.guests[self.c.pk] = {"full": 14}
        self.down.add(self.a.pk)
        self.start("large", 15)
        self.down.clear()
        Compute.objects.filter(pk=self.a.pk).update(maintenance_since=timezone.now())
        self.start("large", 15)

    def test_a_move(self):
        vm = MagicMock(uuid="u-in")
        vm.proxy.instance = self.domain("in", 15)
        self.guests = {self.a.pk: {"web": 14}, self.b.pk: {"db": 1}}
        with self.assertRaises(OperationError):
            spare.refuse_move(vm, self.c)  # from another cluster
        self.guests |= {self.b.pk: {"db": 1, "in": 13}, self.c.pk: {"x": 8}}
        spare.refuse_move(vm, self.c)  # it was not kept before either: within the cluster it may go

    def test_the_policy_is_refused_without_room(self):
        for host in (self.a, self.b, self.c):
            HostSample.objects.create(compute=host, online=True, cores=8, ram=self.size << 30)
        focus.check(Cluster.ALL, [self.a, self.b, self.c])
        self.guests = {self.a.pk: {"web": 12}, self.b.pk: {"db": 12}, self.c.pk: {"x": 12}}
        with self.assertRaisesMessage(ValidationError, "would not all fit: kvm1, kvm2, kvm3"):
            focus.check(Cluster.ALL, [self.a, self.b, self.c])
        focus.check(Cluster.FULL, [self.a, self.b, self.c])
        self.down.add(self.c.pk)
        with self.assertRaisesMessage(ValidationError, "needs all hosts"):
            focus.check(Cluster.ALL, [self.a, self.b, self.c])

    def test_a_vm_that_stays_may_only_follow_again_where_there_is_room(self):
        Instance.objects.filter(name="web").update(remote_restart=False)
        self.guests = {self.a.pk: {"web": 12}, self.b.pk: {"b": 4}, self.c.pk: {"c": 4}}
        url = reverse("instances:set_remote_restart", args=[self.vms["web"].pk])
        self.client.post(url, {"remote_restart": "policy"})
        self.assertIs(Instance.objects.get(name="web").remote_restart, False)
        self.guests[self.b.pk] = {}
        self.client.post(url, {"remote_restart": "policy"})
        self.assertIsNone(Instance.objects.get(name="web").remote_restart)


class RuleTests(Fixture):
    def setUp(self):
        super().setUp()
        self.url = reverse("keep_apart", args=[self.cluster.pk])
        for host in (self.a, self.b, self.c):
            HostSample.objects.create(compute=host, online=True, cores=8, ram=self.size << 30)

    def lacking(self):
        return [host.name for host in spare.lacking([*Compute.objects.order_by("name")])]

    def groups(self, *names, **more):
        return self.client.post(reverse("cluster_groups", args=[self.cluster.pk]), {**{f"group-{host.pk}": name for host, name in zip((self.a, self.b, self.c), names)}, **more})

    def test_groups(self):
        self.guests = {self.a.pk: {"web": 7, "db": 7}, self.c.pk: {"x": 9}}
        self.groups("one", "one", "two", **{"to-one": ["two"], "to-two": ["one", "gone"]})
        self.assertEqual(Cluster.objects.get(pk=self.cluster.pk).failover, {})  # the VMs of kvm1 do not fit in group two
        self.guests[self.c.pk] = {}
        self.groups("one", "one", "two", **{"to-one": ["two"], "to-two": ["one", "gone"]})
        self.assertEqual(Cluster.objects.get(pk=self.cluster.pk).failover, {"one": ["two"], "two": ["one"]})
        with patch("computes.views.read_fleet", return_value=([], {}, [], {}, {}, {})):
            page = self.client.get(reverse("balance") + f"?site={self.cluster.datacenter}&customer=&cluster=lab")
        self.assertContains(page, 'name="to-one" value="two" id="to-1-2" checked')
        self.assertEqual(self.lacking(), [])
        self.guests[self.c.pk] = {"x": 2}
        self.assertEqual(self.lacking(), ["kvm1"])
        where, web = Where(list(Compute.objects.order_by("name"))), Instance.objects.get(name="web")
        self.assertEqual(where.of(web), {self.c.pk})
        web.failover_host = self.b
        self.assertEqual(where.of(web), {self.b.pk})
        web.compute = self.b  # it is there: as the others of the group
        self.assertEqual(where.of(web), {self.c.pk})

    def test_a_host_for_one_vm(self):
        self.guests = {self.a.pk: {"web": 7, "db": 7}, self.b.pk: {"x": 9}}
        self.assertEqual(self.lacking(), [])
        url = reverse("instances:set_remote_restart", args=[self.vms["web"].pk])
        self.client.post(url, {"remote_restart": "policy", "failover_host": str(self.b.pk), "on_crash": "away"})
        self.assertIsNone(Instance.objects.get(name="web").failover_host)  # it has no room there
        self.client.post(url, {"remote_restart": "policy", "failover_host": str(self.c.pk), "on_crash": "away"})
        web = Instance.objects.get(name="web")
        self.assertEqual((web.failover_host, web.on_crash), (self.c, "away"))
        self.guests[self.c.pk] = {"y": 9}
        self.guests[self.b.pk] = {}
        self.assertEqual(self.lacking(), ["kvm1"])  # there is room on kvm2, which is not its host
        for more in ({"failover_host": "999"}, {"on_crash": "never"}):
            self.client.post(url, {"remote_restart": "policy", **more})
            self.assertEqual(Instance.objects.get(name="web").on_crash, "away")
        self.client.post(url, {"remote_restart": "policy", "failover_host": "", "on_crash": ""})
        self.assertIsNone(Instance.objects.get(name="web").failover_host)

    def rule(self, kind, *names, where=()):
        self.client.post(self.url, {"name": kind, "kind": kind, "vm": [self.vms[name].pk for name in names], "where": where})

    def test_only_on_some_hosts(self):
        self.rule("only", "web")
        self.assertFalse(self.cluster.apart_rules.exists())
        self.groups("one", "two", "two")
        self.rule("only", "web", where=[f"host-{self.a.pk}", "group-two"])
        self.assertEqual(self.lacking(), [])
        self.groups("one", "", "")
        self.guests = {self.a.pk: {"web": 15}, self.b.pk: {"x": 9}, self.c.pk: {}}
        self.assertEqual(self.lacking(), [])  # it is bound to its host by the rule, as one that stays there
        with self.assertRaises(OperationError) as refused:
            spare.refuse_start(Compute.objects.get(pk=self.b.pk), self.domain("web", 1))
        self.assertEqual(refused.exception.values, {"rule": "only", "host": "kvm2"})
        rules = Apart.read()
        web = self.vms["web"].pk
        self.assertEqual([rules.allows(web, host.pk) for host in (self.a, self.b)], [True, False])
        self.assertEqual(lost.place([(web, 1)], {self.b.pk: 9, self.c.pk: 9}, {web: [self.b.pk, self.c.pk]}, rules), {})
        self.assertEqual(broken(), [])
        Instance.objects.filter(pk=web).update(compute=self.b)
        self.assertEqual([row["host"].name for row in broken()], ["kvm2"])
        self.assertContains(self.client.get(reverse("attention")), "Not to run on kvm2")

    def test_two_hosts_may_be_lost(self):
        self.guests = {self.a.pk: {"web": 7}, self.b.pk: {"x": 7}, self.c.pk: {"y": 2}}
        self.assertEqual(self.lacking(), [])
        url = reverse("cluster_focus", args=[self.cluster.pk])
        self.client.post(url, {"goal": "all", "tolerate": "2"})
        self.assertEqual(Cluster.objects.get(pk=self.cluster.pk).tolerate, 1)  # both on the third: 16 of 13
        self.guests[self.b.pk] = {"x": 5}
        self.client.post(url, {"goal": "all", "tolerate": "3"})  # none would be left
        self.assertEqual(Cluster.objects.get(pk=self.cluster.pk).tolerate, 1)
        self.client.post(url, {"goal": "all", "tolerate": "2"})
        self.assertEqual(Cluster.objects.get(pk=self.cluster.pk).tolerate, 2)
        with self.assertRaises(OperationError):
            spare.refuse_new(self.c, 2048)

    def test_never_and_preferably(self):
        web = self.vms["web"].pk
        self.rule("never", "web", where=[f"host-{self.b.pk}"])
        self.rule("prefer", "web", where=[f"host-{self.c.pk}"])
        rules = Apart.read()
        self.assertEqual([rules.allows(web, host.pk) for host in (self.a, self.b, self.c)], [True, False, True])
        self.assertEqual([rules.clashes(web, host.pk) for host in (self.a, self.b, self.c)], [1, 2, 0])
        self.assertEqual(lost.place([(web, 1)], {self.a.pk: 9, self.c.pk: 5}, {web: [self.a.pk, self.c.pk]}, rules), {web: self.c.pk})
        self.assertEqual(lost.place([(web, 1)], {self.a.pk: 9, self.c.pk: 0}, {web: [self.a.pk, self.c.pk]}, rules), {web: self.a.pk})
        self.assertEqual([row["rule"].kind for row in broken()], [])
        with self.assertRaises(OperationError):
            spare.refuse_start(Compute.objects.get(pk=self.b.pk), self.domain("web", 1))

    def test_together(self):
        self.rule("together", "web")  # with whom?
        self.rule("together", "web", "db")
        web, db = self.vms["web"].pk, self.vms["db"].pk
        rules, allowed = Apart.read(), {web: [2, 3], db: [2, 3]}
        plan = lost.place([(web, 6), (db, 5)], {2: 10, 3: 11}, allowed, rules)
        self.assertEqual(plan, {web: 3, db: 3})
        plan = lost.place([(web, 6), (db, 5)], {2: 10, 3: 5}, allowed, Apart.read())
        self.assertEqual(plan, {web: 2, db: 3})  # rather apart than off
        self.guests = {self.a.pk: {"web": 7, "db": 7}, self.b.pk: {"x": 2}, self.c.pk: {"y": 2}}
        self.assertEqual(self.lacking(), ["kvm1"])  # each would fit, both on one host do not
        self.assertEqual(broken(), [])
        Instance.objects.filter(pk=web).update(compute=self.b)
        self.assertEqual({row["host"].name for row in broken()}, {"kvm1", "kvm2"})

    def test_in_different_groups(self):
        self.rule("groups", "web", "db")
        self.assertFalse(self.cluster.apart_rules.exists())  # no groups yet
        self.groups("one", "one", "two")
        self.rule("groups", "web", "db")
        Instance.objects.filter(name="web").update(compute=self.b)
        rules, web, db = Apart.read(), self.vms["web"].pk, self.vms["db"].pk
        self.assertEqual((rules.clashes(web, self.a.pk), rules.clashes(web, self.b.pk), rules.clashes(web, self.c.pk)), (1, 1, 0))
        self.assertEqual(neighbours(self.vms["db"], Compute.objects.get(pk=self.a.pk)), ["web"])
        self.assertEqual(neighbours(self.vms["db"], Compute.objects.get(pk=self.c.pk)), [])
        self.assertContains(self.client.get(reverse("attention")), "Together in group one")
        self.assertEqual({vm.pk for row in broken() for vm in row["vms"]}, {web, db})

    def test_a_new_vm(self):
        self.guests = {self.a.pk: {"web": 4}, self.b.pk: {"x": 4}, self.c.pk: {"y": 4}}
        spare.refuse_new(self.a, 2048)
        with self.assertRaises(OperationError):
            spare.refuse_new(self.a, 12000)
        self.groups("one", "two", "two")
        self.rule("only", "web", where=["group-one"])
        rule = self.cluster.apart_rules.get()
        refuse_place(Compute.objects.get(pk=self.a.pk), {"memory": "1", "apart": str(rule.pk)})
        with self.assertRaises(OperationError):
            refuse_place(Compute.objects.get(pk=self.b.pk), {"memory": "1", "apart": str(rule.pk)})


class LostHostTests(Fixture):
    def setUp(self):
        super().setUp()
        now = timezone.now()
        HostSample.objects.create(compute=self.a, online=True, at=now - timedelta(minutes=9))
        self.sample = HostSample.objects.create(compute=self.a, online=False, at=now - timedelta(minutes=5))
        HostSample.objects.filter(pk=self.sample.pk).update(at=now - timedelta(minutes=5))
        HostSample.objects.exclude(pk=self.sample.pk).update(at=now - timedelta(minutes=9))
        HostPower.objects.create(compute=self.a, running=["u-web", "u-db"])
        self.down.add(self.a.pk)
        self.power, self.reached, self.written, self.told = bmc.ON, False, now.timestamp() - 3600, []
        self.enterContext(patch("computes.lost.answers", return_value=False))
        self.enterContext(patch("computes.rescue.reached_by", side_effect=lambda peer, host: self.reached))
        self.enterContext(patch("computes.lost.look", side_effect=lambda peer, disks, media, links: ({disk: (self.written, "nfs") for disk in disks}, set(), set())))
        self.enterContext(patch("computes.bmc.state", side_effect=lambda host: self.power))
        self.switch = self.enterContext(patch("computes.bmc.switch", side_effect=self.cut))
        self.enterContext(patch("computes.lost._others", side_effect=lambda request, host: ([self.b, self.c], {self.b.pk: 5 * GIB, self.c.pk: 5 * GIB})))
        self.enterContext(patch("computes.rescue.alert", side_effect=lambda title, text, **more: self.told.append(text[0]["text"] if isinstance(text, list) else text)))
        self.enterContext(patch("computes.rescue.vms_of"))
        self.missing = {}
        self.enterContext(patch("computes.elsewhere.ask", side_effect=lambda vms, host: {vm.pk: self.missing.get((vm.name, host.name), []) for vm in vms}))

    def cut(self, host, wanted):
        self.assertEqual((host.pk, wanted), (self.a.pk, bmc.OFF))
        self.power = bmc.OFF

    def queued(self):
        rescue.step_all()
        return {Instance.objects.get(pk=op.params["instance"]).name: op.params["target"] for op in Operation.objects.filter(kind="instance.start_elsewhere")}

    def test_its_vms_start_elsewhere(self):
        self.assertEqual(self.queued(), {"web": self.b.pk, "db": self.c.pk})
        self.switch.assert_called_once()
        self.a.refresh_from_db()
        self.assertTrue(self.a.maintenance)
        self.assertEqual(len(self.told), 1)
        self.queued()  # the jobs go on: nothing more is asked for
        self.assertEqual((Operation.objects.count(), len(self.told)), (2, 1))
        # one that failed is tried again later, on the other host
        Operation.objects.update(state=Operation.FAILED, finished_at=timezone.now())
        Operation.objects.first().claims.all().delete()
        Operation.objects.last().claims.all().delete()
        self.queued()
        self.assertEqual(Operation.objects.count(), 2)
        with patch("computes.rescue.timezone.now", return_value=timezone.now() + timedelta(minutes=6)):
            rescue.step_all()
        self.assertEqual(Operation.objects.count(), 4)
        self.assertEqual({op.params["target"] for op in Operation.objects.filter(resource_label__endswith="/web")}, {self.b.pk, self.c.pk})
        self.switch.assert_called_once()

    def test_only_where_its_disks_are(self):
        self.missing = {("web", "kvm2"): [{"text": "no disk"}], ("db", "kvm2"): [{"text": "no disk"}], ("db", "kvm3"): [{"text": "no disk"}]}
        self.assertEqual(self.queued(), {"web": self.c.pk})
        self.assertIn("No other host can take these VMs", Compute.objects.get(pk=self.a.pk).rescue["message"][0]["text"])

    def test_only_on_its_host(self):
        Instance.objects.filter(name="web").update(failover_host=self.c)
        Instance.objects.filter(name="db").update(failover_host=self.b)
        self.assertEqual(self.queued(), {"web": self.c.pk, "db": self.b.pk})

    def test_the_minutes_of_the_cluster(self):
        Cluster.objects.update(lost_after=15)
        self.assertEqual((self.queued(), self.told), ({}, []))
        with patch("computes.rescue.timezone.now", return_value=timezone.now() + timedelta(minutes=11)):
            rescue.step_all()
        self.assertEqual(Operation.objects.count(), 2)
        url = reverse("cluster_focus", args=[self.cluster.pk])
        Cluster.objects.update(goal=Cluster.FULL)
        for sent, kept in (("20", 20), ("2", 20), ("x", 20), ("241", 20), ("3", 3)):
            self.client.post(url, {"goal": "full", "lost_after": sent, "on_crash": "here"})
            self.assertEqual(Cluster.objects.get(pk=self.cluster.pk).lost_after, kept)
        self.assertEqual(Cluster.objects.get(pk=self.cluster.pk).on_crash, "here")

    def test_one_that_stays_is_left(self):
        Instance.objects.filter(name="db").update(remote_restart=False)
        self.assertEqual(list(self.queued()), ["web"])

    def test_capacity_scaling_takes_only_those_asked_for(self):
        Cluster.objects.update(goal=Cluster.FULL)
        self.assertEqual(self.queued(), {})
        self.switch.assert_not_called()
        Instance.objects.filter(name="db").update(remote_restart=True)
        self.assertEqual(list(self.queued()), ["db"])

    def refused(self, text):
        self.assertEqual(self.queued(), {})
        self.switch.assert_not_called()
        self.assertFalse(Compute.objects.get(pk=self.a.pk).maintenance)
        self.queued()
        self.assertEqual(len(self.told), 1)  # once
        self.assertIn(text, Compute.objects.get(pk=self.a.pk).rescue["message"][0]["text"])

    def test_another_host_reaches_it(self):
        self.reached = True
        self.refused("but %(peer)s does")

    def test_no_other_host_could_be_asked(self):
        self.reached = None
        self.refused("could be asked")

    def test_its_disks_are_still_written(self):
        self.written = timezone.now().timestamp()
        self.refused("was written since")

    def test_without_bmc(self):
        Compute.objects.filter(pk=self.a.pk).update(bmc_address="")
        self.refused("has no BMC address")

    def test_a_bmc_of_two_hosts(self):
        Compute.objects.filter(pk=self.b.pk).update(bmc_address=self.a.bmc_address)
        self.refused("BMC address of another host")

    def test_a_silent_bmc(self):
        with patch("computes.bmc.state", side_effect=OperationError("silent")):
            self.refused("could not make sure")

    def test_two_hosts_are_away(self):
        sample = HostSample.objects.create(compute=self.b, online=False)
        HostSample.objects.filter(pk=sample.pk).update(at=timezone.now())
        self.refused("More hosts of the cluster")
        Compute.objects.update(rescue={})
        Cluster.objects.update(tolerate=2)
        self.assertEqual(set(self.queued()), {"web", "db"})

    def test_the_start_order(self):
        StartOrder.objects.create(instance=self.vms["db"], place=1, wait=60)
        StartOrder.objects.create(instance=self.vms["web"], place=2)
        self.assertEqual(list(self.queued()), ["db"])
        self.assertTrue(rescue.step_all())  # more are to come
        self.assertEqual(Operation.objects.count(), 1)
        now = timezone.now()
        Operation.objects.get().claims.all().delete()
        Operation.objects.update(state=Operation.SUCCEEDED, finished_at=now)
        Instance.objects.filter(name="db").update(compute=self.c)
        self.assertEqual(list(self.queued()), ["db"])  # a minute after it
        with patch("computes.rescue.timezone.now", return_value=now + timedelta(seconds=61)):
            self.assertFalse(rescue.step_all())
        self.assertEqual(Operation.objects.count(), 2)

    def test_the_first_get_the_room(self):
        StartOrder.objects.create(instance=self.vms["db"], place=1, wait=0)
        with patch("computes.lost._others", return_value=([self.b], {self.b.pk: 5 * GIB})):
            self.assertEqual(self.queued(), {"db": self.b.pk})
            Operation.objects.get().claims.all().delete()
            Operation.objects.update(state=Operation.FAILED, finished_at=timezone.now())
            self.assertEqual(self.queued(), {"db": self.b.pk, "web": self.b.pk})  # one that fails keeps none waiting

    def test_a_whole_group_is_lost(self):
        sample = HostSample.objects.create(compute=self.b, online=False)
        HostSample.objects.filter(pk=sample.pk).update(at=timezone.now() - timedelta(minutes=5))
        self.down.add(self.b.pk)
        Compute.objects.filter(pk__in=(self.a.pk, self.b.pk)).update(host_group="one")
        Compute.objects.filter(pk=self.c.pk).update(host_group="two")
        Cluster.objects.update(failover={"one": ["two"]})
        self.c.refresh_from_db()
        with patch("computes.lost._others", return_value=([self.c], {self.c.pk: 9 * GIB})):
            self.assertEqual(self.queued(), {"web": self.c.pk, "db": self.c.pk})

    def test_when_nothing_is_done(self):
        for change in ({"maintenance_since": timezone.now()}, {"off_since": timezone.now()}):
            with self.subTest(change=list(change)):
                Compute.objects.filter(pk=self.a.pk).update(maintenance_since=None, off_since=None)
                Compute.objects.filter(pk=self.a.pk).update(**change)
                self.assertEqual((self.queued(), self.told), ({}, []))
        Compute.objects.filter(pk=self.a.pk).update(maintenance_since=None, off_since=None)
        for ago in (2, 64):
            HostSample.objects.exclude(pk=self.sample.pk).update(at=timezone.now() - timedelta(minutes=ago + 1))
            HostSample.objects.filter(pk=self.sample.pk).update(at=timezone.now() - timedelta(minutes=ago))
            self.assertEqual((self.queued(), self.told), ({}, []))
        HostSample.objects.filter(pk=self.sample.pk).update(at=timezone.now() - timedelta(minutes=5))
        HostPower.objects.update(phase=HostPower.STOPPING)  # a power cut
        self.assertEqual((self.queued(), self.told), ({}, []))

    def test_it_is_back(self):
        self.queued()
        HostSample.objects.create(compute=self.a, online=True)
        self.down.clear()
        rescue.step_all()
        self.a.refresh_from_db()
        self.assertEqual(self.a.rescue, {})
        self.assertTrue(self.a.maintenance)

    def test_the_page_says_so(self):
        self.reached = True
        self.queued()
        self.enterContext(patch("computes.lost.power_of", return_value=bmc.ON))
        self.assertContains(self.client.get(reverse("host_failure", args=[self.a.pk])), "The panel does not reach kvm1, but kvm2 does")


class CrashTests(Fixture):
    def setUp(self):
        super().setUp()
        self.states, self.target, self.now, self.told = {"u-web": ("web", 1, 1), "u-db": ("db", 1, 1)}, self.b.pk, timezone.now(), []
        self.enterContext(patch("instances.utils.host_domain_states", side_effect=lambda hosts: {host.pk: self.states if host.pk == self.a.pk else {} for host in hosts}))
        self.enterContext(patch("computes.rescue._target", side_effect=lambda vm: self.target))
        self.enterContext(patch("computes.rescue.timezone.now", side_effect=lambda: self.now))
        self.enterContext(patch("computes.rescue.alert", side_effect=lambda *said, **more: self.told.append(more["event"])))
        self.enterContext(patch("instances.jobs.migration_target", side_effect=lambda vm, pk: Compute.objects.get(pk=pk)))
        self.enterContext(patch("computes.spare.refuse_move"))
        self.enterContext(patch.object(Compute, "proxy", MagicMock()))

    def go(self, minutes=1):
        rescue.step_all()
        self.now += timedelta(minutes=minutes)
        return list(Operation.objects.order_by("created_at").values_list("kind", flat=True))

    def end(self):
        for op in Operation.objects.filter(state=Operation.QUEUED):
            op.claims.all().delete()
        Operation.objects.filter(state=Operation.QUEUED).update(state=Operation.FAILED, finished_at=self.now)

    def test_it_starts_on_another_host_then_on_its_own(self):
        self.states["u-web"] = ("web", 5, 3)
        self.assertEqual(self.go(), [])  # it crashed before the panel looked: nobody knows how long ago
        self.states["u-web"] = ("web", 1, 1)
        self.go()
        self.states["u-web"] = ("web", 5, 3)
        self.assertEqual(self.go(), ["instance.restart_elsewhere"])
        self.assertEqual(self.go(), ["instance.restart_elsewhere"])  # its job is not done
        self.end()
        self.assertEqual(self.go(), ["instance.restart_elsewhere", "instance.restart_here"])
        self.end()
        self.target = None
        self.assertEqual(self.go()[2:], ["instance.restart_here"])
        self.end()
        self.assertEqual((len(self.go()), len(self.go()), self.told), (3, 3, ["vm.fault"]))

    def test_what_is_no_crash(self):
        self.go()
        for reason in (1, 2, 4, 6, 7):  # shut down, forced off, moved away, did not start, went back to a snapshot
            self.states["u-web"] = ("web", 5, reason)
            self.assertEqual(self.go(), [])
        self.states["u-web"] = ("web", 1, 1)
        self.go(minutes=20)
        self.states["u-web"] = ("web", 5, 3)
        self.assertEqual(self.go(), [])  # the worker did not look for 20 minutes

    def test_one_that_moved_and_did_not_start(self):
        self.go()
        self.states["u-web"] = ("web", 5, 3)
        self.go()
        Operation.objects.update(intent={"starting": True})
        self.end()
        self.states["u-web"] = ("web", 5, 0)
        self.assertEqual(self.go()[1:], ["instance.restart_here"])
        self.end()
        self.states["u-web"] = ("web", 1, 1)
        self.go()
        self.states["u-web"] = ("web", 5, 2)  # someone forced it off since
        self.assertEqual(len(self.go()), 2)

    def test_first_on_its_host(self):
        Cluster.objects.update(on_crash=Cluster.HERE_FIRST)
        self.go()
        self.states["u-web"] = ("web", 5, 3)
        self.assertEqual(self.go(), ["instance.restart_here"])
        self.end()
        self.assertEqual(self.go()[1:], ["instance.restart_elsewhere"])
        self.end()
        self.assertEqual(self.go()[2:], ["instance.restart_here"])  # it could not go there

    def test_only_on_its_host(self):
        for vm in ({"on_crash": "here"}, {"remote_restart": False, "on_crash": ""}):
            with self.subTest(vm=vm):
                Operation.objects.all().delete()
                Cluster.objects.update(restarts={})
                self.states["u-web"] = ("web", 1, 1)
                Instance.objects.filter(name="web").update(**vm)
                self.go()
                self.states["u-web"] = ("web", 5, 3)
                self.assertEqual(self.go(), ["instance.restart_here"])
                self.end()
                self.assertEqual(self.go()[1:], ["instance.restart_here"])
                self.end()

    def test_capacity_scaling_starts_none_by_itself(self):
        Cluster.objects.update(goal=Cluster.FULL)
        self.go()
        self.states["u-web"] = ("web", 5, 3)
        self.assertEqual(self.go(), [])

    def test_the_job_moves_it_and_starts_it(self):
        self.go()
        self.states["u-web"] = ("web", 5, 3)
        self.go()
        op, proxy = Operation.objects.get(), MagicMock(**{"instance.state.return_value": [5, 3], "start.return_value": 0})
        ctx = MagicMock(**{"record_intent.side_effect": lambda **more: op.intent.update(more)})

        def move(target, vm, *_args, **_more):
            Instance.objects.filter(pk=vm.pk).update(compute=target)
        kind = get_kind(op.kind)
        with patch.object(Instance, "proxy", proxy), patch.object(Instance, "runs_as_saved"), patch("instances.utils.migrate_instance", side_effect=move):
            kind.precheck(op, ctx)
            kind.run(op, ctx)
        proxy.start.assert_called_once_with()
        self.assertEqual(Instance.objects.get(name="web").compute, self.b)
        self.assertTrue(op.intent["starting"])
        self.assertIn("start again on kvm2 after a crash", str(kind.log_entry(op, Operation.SUCCEEDED)))
        # the worker stopped in between: it moved, but is off
        dom = MagicMock(**{"isActive.return_value": False})
        with patch("instances.jobs._domain", side_effect=lambda host, uuid: dom if host == self.b.pk else None), patch("instances.jobs._shut_off_again"), \
                patch("instances.jobs._moved", return_value={}), patch("instances.jobs.utils.record_migration"):
            self.assertEqual(kind.reconcile(op).state, Operation.FAILED)
            dom.isActive.return_value = True
            self.assertEqual(kind.reconcile(op).state, Operation.SUCCEEDED)

    def test_the_job_looks_again(self):
        vm = Instance.objects.get(name="web")
        for state, refused in (([5, 3], False), ([5, 1], True), ([1, 1], True)):
            with self.subTest(state=state), patch.object(Instance, "proxy", MagicMock(**{"instance.state.return_value": state})):
                if refused:
                    with self.assertRaises(OperationError):
                        rescue.refuse_stale(vm)
                else:
                    rescue.refuse_stale(vm)
        Cluster.objects.update(goal=Cluster.FULL)
        with patch.object(Instance, "proxy", MagicMock(**{"instance.state.return_value": [5, 3]})), self.assertRaises(OperationError):
            rescue.refuse_stale(vm)


class ReachedTests(TestCase):
    def test_the_answer_of_the_other_host(self):
        peer, host = Compute(name="p", hostname="p", type=2), Compute(name="h", hostname="h.example:2222", type=2)
        with patch("computes.rescue.ssh", return_value=["true"]), patch("computes.rescue.subprocess.run") as run:
            for said, answer in ((b"yes\n", True), (b"no\n", False), (b"", None)):
                run.return_value = MagicMock(stdout=said)
                self.assertIs(rescue.reached_by(peer, host), answer)
            self.assertIn(b"set -- h.example 2222", run.call_args.kwargs["input"])
        self.assertIsNone(rescue.reached_by(Compute(name="t", hostname="t", type=1), host))

    def test_the_script(self):
        host, peer = Compute(name="h", hostname="127.0.0.1:9", type=2), Compute(name="p", hostname="p", type=2)
        with patch("computes.rescue.ssh", return_value=["sh"]):
            self.assertIs(rescue.reached_by(peer, host), True)  # refused: its network answers
        with patch("computes.rescue.ssh", return_value=["sh"]):
            self.assertIs(rescue.reached_by(peer, Compute(name="h", hostname="nowhere.invalid", type=2)), False)
        self.assertTrue(lost.LATE)


class ElsewhereTests(Fixture):
    def setUp(self):
        super().setUp()
        self.files, self.told = {"kvm2": {"/nfs/web.qcow2": (1, "nfs"), "/nfs/db.qcow2": (1, "xfs")}, "kvm3": {"/nfs/web.qcow2": (1, "nfs")}}, []
        self.enterContext(patch("computes.lost.look", side_effect=lambda host, disks, media, links: (self.files.get(host.name, {}), set(), set())))
        self.enterContext(patch("computes.elsewhere.alert", side_effect=lambda title, why, **more: self.told.append((more["vm"].name, more.get("resolved", False)))))

    def look(self):
        elsewhere.look(Cluster.objects.get(pk=self.cluster.pk))
        return {vm.name: elsewhere.ready(vm) for vm in Instance.objects.all()}

    def test_disks_are_looked_for_continually(self):
        self.assertEqual(self.look(), {"web": True, "db": False})
        self.look()
        self.assertEqual(self.told, [("db", False)])  # once
        page = self.client.get(reverse("attention"))
        self.assertContains(page, "On kvm2 the disk /nfs/db.qcow2 is not on storage that hosts share")
        self.files["kvm2"]["/nfs/db.qcow2"] = (1, "nfs")
        self.assertEqual(self.look(), {"web": True, "db": True})
        self.assertEqual(self.told, [("db", False), ("db", True)])
        # one host that lacks a disk is told of in its settings, no more
        rows = restart_copy.state(Instance.objects.get(name="db"))
        self.assertIn((True, "Its disks and networks are there on: kvm2"), rows)
        self.assertIn((None, "kvm3 does not have the disk /nfs/db.qcow2"), rows)

    def test_a_host_that_is_away_keeps_its_answer(self):
        self.look()
        self.down |= {self.b.pk, self.c.pk}
        self.files = {}
        self.assertEqual(self.look(), {"web": True, "db": False})
        Instance.objects.update(elsewhere={})
        self.assertEqual(self.look(), {"web": None, "db": None})  # not known, and no finding

    def test_only_on_hosts_it_may_go_to(self):
        Instance.objects.filter(name="web").update(failover_host=self.b)
        self.files["kvm2"].pop("/nfs/web.qcow2")
        self.assertIs(self.look()["web"], False)  # kvm3 has it
        Instance.objects.filter(name="web").update(remote_restart=False)
        self.assertIsNone(self.look()["web"])  # nothing is asked of it

    def test_networks(self):
        SavedConfig.objects.filter(instance__name="web").update(xml="<domain><devices><interface type='network'><source network='dmz'/></interface><interface type='bridge'><source bridge='br9'/></interface></devices></domain>")
        self.look()
        self.assertIn("does not have these networks", Instance.objects.get(name="web").elsewhere["hosts"][str(self.b.pk)][0]["text"])

    def test_the_task_asks_again_after_a_change(self):
        with patch("computes.elsewhere.look") as look:
            elsewhere.run()
            elsewhere._running.join()
            self.assertEqual(look.call_count, 1)
            Instance.objects.update(elsewhere={"at": timezone.now().timestamp(), "hosts": {}})
            elsewhere.run()
            self.assertEqual(look.call_count, 1)
            focus.ask_again(self.cluster)
            elsewhere.run()
            elsewhere._running.join()
            self.assertEqual(look.call_count, 2)
