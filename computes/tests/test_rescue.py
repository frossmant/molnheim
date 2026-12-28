"""What high availability does by itself: the room it keeps, a lost host's VMs started elsewhere, and a crashed VM started again."""
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from appsettings.models import AppSettings
from appsettings.settings import app_settings
from computes import availability, bmc, elsewhere, focus, frozen, lost, redundancy, rescue, spare
from computes.apart import Apart, broken, neighbours
from computes.balance import propose, spread
from computes.failover import Where, behaviour, group_of
from computes.models import Cluster, Compute, Loss, Tag
from instances import restart_copy
from instances.models import HostSample, Instance, LostStart, SavedConfig
from instances.jobs import refuse_place
from operations import heartbeat
from molnheim.common_tags import redundancy_choice
from operations.jobs import get_kind
from operations.models import Operation
from power.models import HostPower, StartOrder
from vrtManager.util import OperationError

GIB = 1 << 20  # KiB
WORK = frozen.work
XML = "<domain><memory>{}</memory><devices><disk type='file' device='disk'><source file='/nfs/{}.qcow2'/></disk></devices></domain>"


class Fixture(TestCase):
    def setUp(self):
        self.boss = get_user_model().objects.create_superuser("rescuer")
        self.client.force_login(self.boss)
        self.a, self.b, self.c = (Compute.objects.create(name=name, hostname=name, login="root", type=2, cluster="lab", bmc_address=f"192.0.2.{n}")
                                  for n, name in enumerate(("kvm1", "kvm2", "kvm3"), 1))
        self.cluster = Cluster.of(self.a)
        Cluster.objects.filter(pk=self.cluster.pk).update(lost_after=3, on_crash=Cluster.AWAY)
        self.pool()
        self.vms = {name: self.vm(name, self.a, 4) for name in ("web", "db")}
        self.down, self.guests, self.size = set(), {self.a.pk: {"web": 4, "db": 4}}, 16
        me = self
        self.enterContext(patch.object(Compute, "status", property(lambda host: host.pk not in me.down)))
        self.enterContext(patch.object(Compute, "connection", property(lambda host: me.connection(host.pk))))

    def pool(self, **changes):
        """A group of all hosts, where any takes over for any other: all VMs are redundant, and it keeps room."""
        group = {"name": "All", "mode": "pool", "same": False, "both": False, "everyone": True, "room": True, "sides": [{"hosts": [self.a.pk, self.b.pk, self.c.pk]}], **changes}
        Cluster.objects.filter(pk=self.cluster.pk).update(redundancy=[group], failover=redundancy.derive([group])[1])
        redundancy.tidy()
        for host in (self.a, self.b, self.c):
            host.refresh_from_db()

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
        self.pool(room=False, everyone=False)
        self.start("large", 15)

    def test_nothing_is_refused_while_a_host_is_away(self):
        self.guests[self.c.pk] = {"full": 14}
        self.down.add(self.a.pk)
        self.start("large", 15)
        self.down.clear()
        Compute.objects.filter(pk=self.a.pk).update(maintenance_since=timezone.now())
        self.start("large", 15)

    def test_room_is_kept_for_those_that_are_off(self):
        """Two VMs of 6 GiB in the group take 12 of the 16 on each host, on or off."""
        self.pool(everyone=False)
        Instance.objects.all().delete()
        self.vms = {name: self.vm(name, self.a, 6) for name in ("one", "two")}
        self.guests = {}
        new = lambda host, gib, redundant=None: spare.refuse_new(host, gib * 1024, redundant)  # noqa: E731
        new(self.b, 15)  # none is in the group yet
        Instance.objects.update(remote_restart=True)
        with self.assertRaises(OperationError) as refused:
            new(self.a, 4)  # beside them, where they are
        self.assertIn("also for those that are off", refused.exception.args[0])
        new(self.a, 3)
        # with three hosts one of the others may be filled, not both
        new(self.b, 12)
        self.guests = {self.c.pk: {"else": 12}}
        with self.assertRaises(OperationError):
            new(self.b, 4)
        new(self.b, 3)  # outside the group it needs no room elsewhere
        with self.assertRaises(OperationError):
            new(self.b, 3 + 1, True)
        self.start("one", 6, self.a)  # its own room is there
        with self.assertRaises(OperationError):
            spare.refuse_grow(self.vms["one"], 12 * 1024)
        self.vms["other"] = self.vm("other", self.a, 1)
        spare.refuse_grow(self.vms["other"], 12 * 1024)  # not in the group: looked at when it starts

    def test_what_a_new_vm_may_take_is_said_before(self):
        """The same numbers as the refusal goes by, to the MiB."""
        self.pool(everyone=False)
        self.vms["two"] = self.vm("two", self.b, 6)
        Instance.objects.filter(name__in=("web", "two")).update(remote_restart=True)
        self.guests = {self.a.pk: {"web": 4}, self.b.pk: {"two": 6}, self.c.pk: {"x": 8}}
        answer = self.client.get(reverse("host_room", args=[self.a.pk])).json()
        here, others = answer["here"], answer["others"]
        self.assertEqual((here["group"], [row["name"] for row in others]), ("All", ["kvm2", "kvm3"]))
        for host, row in zip((self.a, self.b, self.c), (here, *others)):
            for redundant, most in (("yes", row["inside"]["yes"]), ("no", row["no"])):
                with self.subTest(host=host.name, redundant=redundant):
                    self.assertGreater(most, 0)
                    spare.refuse_new(host, most >> 10, redundant)
                    if redundant == "yes" or host != self.c:  # nothing of the group is on c: its memory may be given twice, and the page warns
                        with self.assertRaises(OperationError):
                            spare.refuse_new(host, (most >> 10) + 1, redundant)
        self.assertEqual(here["kept"], here["size"] - here["used"] - spare.OWN - here["no"])
        self.guests[self.c.pk] = {"x": 14}  # now web and two can only start on a and b
        self.assertEqual(self.client.get(reverse("host_room", args=[self.a.pk])).json()["here"]["kept"], 6 * GIB)
        with patch("computes.views.read_hosts"):
            page = self.client.get(reverse("availability") + f"?site={self.cluster.datacenter}&customer=&cluster=lab").content.decode()
        self.assertIn("is-kept", page)
        self.assertIn(">two</a>", page)
        self.pool(room=False)
        here = self.client.get(reverse("host_room", args=[self.a.pk])).json()["here"]
        self.assertEqual((here["group"], here["kept"], here["no"]), ("", 0, 11 * GIB))
        self.down.add(self.a.pk)
        self.assertIsNone(self.client.get(reverse("host_room", args=[self.a.pk])).json()["here"])

    def test_how_many_more(self):
        self.pool()
        Instance.objects.all().delete()
        hosts = [self.a, self.b, self.c]
        found = {host.pk: 16 * GIB for host in hosts}, {host.pk: {} for host in hosts}
        # one lost of three: 15 GiB on each of the two others hold 3 of 4 GiB each
        self.assertEqual(spare.more(found, spare.Rules(hosts), [host.pk for host in hosts], 4 * GIB, group_of(Cluster.of(self.a), self.a.pk)["id"]), 6)
        self.assertEqual(spare.more(found, spare.Rules(hosts), [host.pk for host in hosts], 16 * GIB, group_of(Cluster.of(self.a), self.a.pk)["id"]), 0)

    def test_a_new_vm_is_in_the_group_or_not(self):
        web = Instance.objects.get(name="web")
        for everyone, choice, kept in ((False, "yes", True), (False, "no", None), (False, "", None), (True, "yes", None), (True, "no", False), (True, "x", None)):
            with self.subTest(everyone=everyone, choice=choice):
                self.pool(everyone=everyone)
                Instance.objects.filter(pk=web.pk).update(remote_restart=None)
                focus.start_as(Instance.objects.get(pk=web.pk), choice)
                self.assertIs(Instance.objects.get(pk=web.pk).remote_restart, kept)
        self.assertIn("All", render_to_string("redundancy_choice.html", redundancy_choice(self.a)))
        Cluster.objects.update(redundancy=[])
        self.assertNotIn("select", render_to_string("redundancy_choice.html", redundancy_choice(self.a)))

    def test_a_move(self):
        vm = MagicMock(uuid="u-in")
        vm.proxy.instance = self.domain("in", 15)
        self.guests = {self.a.pk: {"web": 14}, self.b.pk: {"db": 1}}
        with self.assertRaises(OperationError):
            spare.refuse_move(vm, self.c)  # from another cluster
        self.guests |= {self.b.pk: {"db": 1, "in": 13}, self.c.pk: {"x": 8}}
        spare.refuse_move(vm, self.c)  # it was not kept before either: within the cluster it may go

    def test_a_group_is_refused_without_room(self):
        for host in (self.a, self.b, self.c):
            HostSample.objects.create(compute=host, online=True, cores=8, ram=self.size << 30)
        hosts = [self.a, self.b, self.c]
        focus.check(Cluster.of(self.a), hosts)
        self.guests = {self.a.pk: {"web": 12}, self.b.pk: {"db": 12}, self.c.pk: {"x": 12}}
        Instance.objects.filter(name="db").update(compute=self.b)
        with self.assertRaisesMessage(ValidationError, "on the others if one is lost: kvm1, kvm2, kvm3."):
            focus.check(Cluster.of(self.a), hosts)
        self.down.add(self.c.pk)
        with self.assertRaisesMessage(ValidationError, "all hosts of the group must answer"):
            focus.check(Cluster.of(self.a), hosts)

    def test_a_vm_that_stays_may_only_follow_again_where_there_is_room(self):
        Instance.objects.filter(name="web").update(remote_restart=False)
        Instance.objects.filter(name="db").delete()
        self.guests = {self.a.pk: {"web": 12}, self.b.pk: {"b": 4}, self.c.pk: {"c": 4}}
        url = reverse("instances:set_remote_restart", args=[self.vms["web"].pk])
        self.client.post(url, {"remote_restart": "policy"})
        self.assertIs(Instance.objects.get(name="web").remote_restart, False)
        self.guests[self.b.pk] = {}
        self.client.post(url, {"remote_restart": "policy"})
        self.assertIsNone(Instance.objects.get(name="web").remote_restart)


class RuleFixture(Fixture):
    def groups(self, *sides, mode="spread", name="Main", was="", **more):
        """sides: a, b or c for each host, or nothing. was: the group that is changed."""
        if not was:
            Cluster.objects.filter(pk=self.cluster.pk).update(redundancy=[group for group in self.saved().redundancy if group["name"] != "All"])
            redundancy.tidy()
        sent = {f"at-{host.pk}": side for host, side in zip((self.a, self.b, self.c), sides)}
        return self.client.post(reverse("cluster_redundancy", args=[self.cluster.pk]) + (f"?group={was}" if was else ""),
                                {"group_name": name, "mode": mode, "on_crash": "first", "on_hang": "tell", "lost_after": "15", "vms": "all", "room": "on", **sent, **more})

    def saved(self):
        return Cluster.objects.get(pk=self.cluster.pk)


class RuleTests(RuleFixture):
    def setUp(self):
        super().setUp()
        self.url = reverse("keep_apart", args=[self.cluster.pk])
        self.enterContext(patch("computes.views.read_hosts"))
        for host in (self.a, self.b, self.c):
            HostSample.objects.create(compute=host, online=True, cores=8, ram=self.size << 30)

    def lacking(self):
        return [host.name for host in spare.tight(self.saved(), [*Compute.objects.order_by("name")])]

    def test_groups(self):
        self.guests = {self.a.pk: {"web": 7, "db": 7}, self.c.pk: {"x": 9}}
        self.groups("a", "a", "b")
        self.assertEqual(self.saved().redundancy, [])  # the VMs of kvm1 do not fit on kvm3
        self.guests[self.c.pk] = {}
        for wrong in ({"name": " "}, {"mode": "other"}):
            self.groups("a", "a", "b", **wrong)
            self.assertEqual(self.saved().redundancy, [])
        self.groups("a", "a", "")  # nothing on the other side
        self.assertEqual(self.saved().redundancy, [])
        self.groups("a", "a", "b")
        self.assertEqual(self.saved().failover, {"Main: A": ["Main: B"], "Main: B": ["Main: A"]})
        self.assertEqual(Compute.objects.get(pk=self.b.pk).host_group, "Main: A")
        with patch("computes.inventory.tree", return_value={"active_cluster": self.cluster.pk}), patch("computes.views.read_hosts"):
            page = self.client.get(reverse("availability") + f"?site={self.cluster.datacenter}&customer=&cluster=lab")
        self.assertContains(page, 'data-board data-mode="spread"')
        self.assertContains(page, f'data-need="{14 * GIB}"')
        self.assertEqual(self.lacking(), [])
        self.guests[self.c.pk] = {"x": 2}
        self.assertEqual(self.lacking(), ["kvm1", "kvm2"])  # the whole side is one that may be lost
        self.guests = {self.a.pk: {"web": 7}, self.b.pk: {"db": 7}, self.c.pk: {"x": 2}}
        self.assertEqual(self.lacking(), ["kvm1", "kvm2"])  # each alone would fit there, not both
        where, web = Where(list(Compute.objects.order_by("name"))), Instance.objects.get(name="web")
        self.assertEqual(where.of(web), {self.c.pk})
        web.failover_host = self.b
        self.assertEqual(where.of(web), {self.b.pk})
        web.compute = self.b  # it is there: as the others of the side
        self.assertEqual(where.of(web), {self.c.pk})
        # renamed: the rules that name the side follow; removed: they no longer do
        self.guests = {}
        rule = self.cluster.apart_rules.create(name="r", kind="only", groups=["Main: B"])
        self.groups("a", "a", "b", name="New", was="Main")
        rule.refresh_from_db()
        self.assertEqual(rule.groups, ["New: B"])
        self.groups(was="New", delete="1")
        self.assertEqual((self.saved().failover, self.cluster.apart_rules.count(), Compute.objects.get(pk=self.b.pk).host_group), ({}, 0, ""))

    def test_what_a_group_does(self):
        Instance.objects.update(remote_restart=None)
        Cluster.objects.update(on_crash="here", lost_after=20)
        url = reverse("cluster_redundancy", args=[self.cluster.pk])
        self.assertContains(self.client.get(url), 'value="20"')  # begins as the cluster does
        self.pool(room=False, everyone=False)
        self.assertFalse(focus.restarted([self.a]))
        self.groups("a", "b", "", on_crash="away", on_hang="restart", lost_after="7", failback="on")
        does = behaviour(self.saved(), self.a.pk)
        self.assertEqual((group_of(self.saved(), self.a.pk)["everyone"], does.on_crash, does.on_hang, does.lost_after, does.failback, does.crash_others), (True, "away", "restart", 7, True, False))
        self.assertEqual({vm.name for vm in focus.restarted([self.a])}, {"web", "db"})
        self.assertEqual(focus.answers([self.a])[self.vms["web"].pk].crash, "away")
        web = self.vms["web"]
        Instance.objects.filter(pk=web.pk).update(remote_restart=False)  # its own word goes first
        self.assertEqual(focus.answers([self.a])[web.pk], focus.Answer(False, False, "", hang="restart"))  # left out, and moved as any other
        Instance.objects.filter(pk=web.pk).update(pinned=True)
        self.assertTrue(focus.answers([self.a])[web.pk].stays)
        self.assertEqual(behaviour(self.saved(), self.c.pk).lost_after, 20)  # in no group: the cluster's
        self.assertContains(self.client.get(url + "?group=Main"), 'value="7"')
        # a refused form shows what was sent
        page = self.groups("a", "b", "", was="Main", lost_after="999")
        self.assertContains(page, "3 to 240 minutes")
        self.assertContains(page, f'name="at-{self.b.pk}" value="b"')
        self.assertEqual(self.saved().redundancy[0]["behaviour"]["lost_after"], 7)
        # only those that are added, and one that is taken out again
        self.groups("a", "b", "", was="Main", vms="chosen", vm=[self.vms["db"].pk])
        self.assertEqual({vm.name for vm in focus.restarted([self.a])}, {"db"})
        self.groups("a", "b", "", was="Main", vms="chosen", vm=[web.pk])
        self.assertEqual({vm.name for vm in focus.restarted([self.a])}, {"web"})
        self.assertFalse(focus.answers([self.c]).get(web.pk))
        # another group may have the same hosts, but not its name
        self.assertContains(self.groups("a", "b", "c"), "Another redundancy group has this name")
        self.assertContains(self.client.get(url), f'data-host="{self.a.pk}"')
        self.assertEqual(self.client.get(url + "?group=other").status_code, 302)
        self.client.post(reverse("redundancy_others", args=[self.cluster.pk]), {"on_hang": "restart", "crash_others": "on"})
        self.assertEqual((self.saved().on_hang, self.saved().crash_others, behaviour(self.saved(), self.a.pk).on_hang), ("restart", True, "tell"))

    def test_a_host_leaves_the_cluster(self):
        self.groups("a", "a", "b")
        Cluster.objects.filter(pk=self.cluster.pk).update(name="renamed")  # its hosts follow a moment later
        redundancy.tidy()
        self.assertEqual(len(self.saved().redundancy[0]["sides"][0]["hosts"]), 2)
        Cluster.objects.filter(pk=self.cluster.pk).update(name="lab")
        Cluster.objects.create(name="other", datacenter=self.cluster.datacenter, customer=self.cluster.customer)
        Compute.objects.filter(pk=self.a.pk).update(cluster="other")
        redundancy.tidy()
        self.assertEqual(self.saved().redundancy[0]["sides"][0]["hosts"], [self.b.pk])
        self.assertEqual([host.host_group for host in Compute.objects.order_by("name")], ["", "Main: A", "Main: B"])
        Compute.objects.filter(pk=self.b.pk).update(cluster="other")
        redundancy.tidy()  # a side is empty
        self.assertEqual((self.saved().redundancy, self.saved().failover, Compute.objects.exclude(host_group="").count()), ([], {}, 0))

    def test_its_own_side_first(self):
        self.groups("a", "a", "b", same="on")
        where, web = Where(list(Compute.objects.order_by("name"))), Instance.objects.get(name="web")
        self.assertEqual((where.of(web), where.of_first(web)), ({self.b.pk, self.c.pk}, [{self.b.pk}]))
        vms = list(Instance.objects.order_by("name"))
        room = {self.b.pk: 5 * GIB, self.c.pk: 9 * GIB}
        rows = lost.outlook(vms, {vm.uuid for vm in vms}, [self.b, self.c], room, None, alive=False, where=where.of, near=where.of_first)
        self.assertEqual(sorted(vm.goes for vm in rows), ["kvm2", "kvm3"])  # the one that no longer fits goes across

    def test_the_side_for_disaster_recovery(self):
        self.groups("a", "b", "c", both="on")
        cluster = self.saved()
        self.assertEqual(cluster.failover["Main: A"], ["Main: B", "Main: C (DR site)"])
        self.assertEqual(redundancy.standing_by(cluster), {self.c.pk})  # the VMs run on A and B
        where, web = Where(list(Compute.objects.order_by("name"))), Instance.objects.get(name="web")
        self.assertEqual((where.of(web), where.of_first(web)), ({self.b.pk, self.c.pk}, [{self.b.pk}]))
        # no balancing and no emptied host sends a VM there, even when A and B are full
        sizes, rules = {host.pk: (100, 8) for host in (self.a, self.b, self.c)}, Apart.read()
        every = {self.a.pk, self.b.pk, self.c.pk}
        loads = {self.a.pk: (95, 8), self.b.pk: (95, 8), self.c.pk: (0, 0)}
        self.assertEqual(propose(loads, [(web.pk, self.a.pk, 10, 1, every - {self.a.pk})], dict.fromkeys(every, 40), sizes, rules)[0], [])
        rest = {pk: load for pk, load in loads.items() if pk != self.a.pk}
        self.assertEqual(spread(rest, [(web.pk, 10, 1, True, {self.b.pk, self.c.pk})], dict.fromkeys(rest, 40), sizes, rules)[0], {web.pk: self.b.pk})
        self.assertEqual(spread(rest, [(web.pk, 10, 1, True, {self.b.pk, self.c.pk})], {self.b.pk: 0, self.c.pk: 40}, sizes, rules)[0], {})
        self.assertEqual(redundancy.suggest(cluster, [self.a, self.c]), [self.a])
        self.assertEqual(redundancy.lost_with(cluster, self.a), ({self.a.pk}, {self.a.pk, self.b.pk}, True))
        self.assertEqual(redundancy.lost_with(cluster, self.c), ({self.c.pk}, set(), True))
        with patch("computes.inventory.tree", return_value={"active_cluster": self.cluster.pk}), patch("computes.views.read_hosts"):
            page = self.client.get(reverse("availability") + f"?site={self.cluster.datacenter}&customer=&cluster=lab")
        self.assertRegex(page.content.decode(), 'data-board data-mode="spread" data-third')
        Cluster.objects.create(name="other", datacenter=self.cluster.datacenter, customer=self.cluster.customer)
        Compute.objects.filter(pk=self.c.pk).update(cluster="other")
        redundancy.tidy()  # without its host there is no C
        self.assertEqual((len(self.saved().redundancy[0]["sides"]), self.saved().redundancy[0]["both"]), (2, False))

    def test_the_secondary_stands_by(self):
        self.groups("a", "a", "b", mode="standby")
        self.assertEqual(redundancy.standing_by(self.saved()), {self.c.pk})
        self.assertEqual([host.name for host in redundancy.suggest(self.saved(), [self.a, self.b, self.c])], ["kvm1", "kvm2"])
        rules, web = Apart.read(), self.vms["web"].pk
        self.assertEqual([rules.clashes(web, host.pk) for host in (self.a, self.c)], [0, 1])
        # balancing moves a VM home, and none across
        sizes = {host.pk: (100, 8) for host in (self.a, self.b, self.c)}
        vms = [(web, self.c.pk, 10, 1, {self.a.pk, self.b.pk})]
        moves, _after = propose({self.a.pk: (50, 4), self.b.pk: (60, 4), self.c.pk: (10, 1)}, vms, {pk: 40 for pk in sizes}, sizes, rules)
        self.assertEqual(moves, [(web, self.c.pk, self.a.pk)])
        Instance.objects.filter(pk=web).update(compute=self.a)
        moves, _after = propose({self.a.pk: (90, 8), self.b.pk: (90, 8), self.c.pk: (0, 0)}, [(web, self.a.pk, 10, 1, {self.b.pk, self.c.pk})], {pk: 40 for pk in sizes}, sizes, Apart.read())
        self.assertEqual(moves, [])

    def test_both_sides_active(self):
        self.groups("a", "b", "")
        for host, used in ((self.a, 70), (self.b, 20), (self.c, 90)):
            host.ram_usage = used
        self.assertEqual([host.name for host in redundancy.suggest(self.saved(), [self.a, self.b, self.c])], ["kvm2", "kvm3"])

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
        self.client.post(self.url, {"name": kind, "kind": kind, "scope": "instances", "instances": [self.vms[name].pk for name in names], "where": where})

    def test_only_on_some_hosts(self):
        self.rule("only", "web")
        self.assertFalse(self.cluster.apart_rules.exists())
        self.groups("a", "b", "b")
        self.rule("only", "web", where=[f"host-{self.a.pk}", "group-Main: B"])
        self.assertEqual(self.lacking(), [])
        self.groups(was="Main", delete="1")
        self.assertEqual(self.cluster.apart_rules.get().groups, [])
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

    def test_a_vm_remembers_its_group(self):
        web, d = self.vms["web"], Compute.objects.create(name="kvm4", hostname="kvm4", login="u", type=2, datacenter=self.a.datacenter, customer="", cluster="lab")
        self.groups("a", "b", "", vms="chosen", vm=[web.pk])
        key = self.saved().redundancy[0]["id"]
        self.assertEqual(Instance.objects.get(pk=web.pk).redundancy_group, key)
        other = {"id": "other", "name": "Two", "mode": "pool", "same": False, "both": False, "everyone": False, "room": False, "sides": [{"hosts": [self.c.pk, d.pk]}], "behaviour": {}}
        Cluster.objects.filter(pk=self.cluster.pk).update(redundancy=[*self.saved().redundancy, other])
        redundancy.tidy()
        plan = Apart.read()
        self.assertEqual([plan.clashes(web.pk, host.pk) for host in (self.b, self.c)], [0, 1])
        self.assertEqual(focus.outside(), [])
        # on a host of another group it is not redundant, and that is told
        Instance.objects.filter(pk=web.pk).update(compute=self.c)
        answer = focus.answers([self.c])[web.pk]
        self.assertEqual((answer.on, answer.outside), (False, True))
        self.assertEqual([(vm.name, vm.home) for vm in focus.outside()], [("web", "Main")])
        self.assertEqual(list(availability.standing(list(Instance.objects.filter(pk=web.pk).select_related("compute"))).values()), ["look"])
        self.assertContains(self.client.get(reverse("attention")), "but kvm3 is not in it")
        self.assertEqual([Apart.read().clashes(web.pk, host.pk) for host in (self.a, self.c)], [0, 1])  # balancing brings it back
        # its form keeps the group, and one of the group here does not take it out of its own
        url = reverse("instances:set_remote_restart", args=[web.pk])
        with patch("instances.views.get_instance", side_effect=lambda user, pk, **more: Instance.objects.get(pk=pk)):
            self.client.post(url, {"remote_restart": "keep", "can_pin": "1", "pinned": "on", "on_crash": "here"})
        web.refresh_from_db()
        self.assertEqual((web.redundancy_group, web.remote_restart, web.pinned, web.on_crash), (key, True, True, "here"))
        self.groups("a", "b", "", was="Main", name="Renamed", vms="chosen")
        self.assertEqual([vm.home for vm in focus.outside()], ["Renamed"])
        # once its group is gone, it is in none, nor in the next
        Instance.objects.filter(pk=web.pk).update(compute=self.a)
        self.client.post(reverse("cluster_redundancy", args=[self.cluster.pk]) + "?group=Renamed", {"delete": "1"})
        web.refresh_from_db()
        self.assertEqual((web.remote_restart, web.redundancy_group), (None, ""))

    def test_a_group_of_all_misses_its_vms(self):
        web = self.vms["web"]
        self.groups("a", "b", "", room="")
        redundancy.tidy()
        key = self.saved().redundancy[0]["id"]
        self.assertEqual(set(Instance.objects.values_list("remote_restart", "redundancy_group")), {(None, key)})
        Instance.objects.filter(pk=web.pk).update(compute=self.c)
        redundancy.tidy()
        self.assertEqual([vm.name for vm in focus.outside()], ["web"])
        self.assertTrue(focus.answers([self.c])[web.pk].outside)
        self.assertEqual([Apart.read().clashes(web.pk, host.pk) for host in (self.a, self.c)], [0, 1])
        # as the group of its host again, which is none: it is no longer missed
        with patch("instances.views.get_instance", side_effect=lambda user, pk, **more: Instance.objects.get(pk=pk)):
            self.client.post(reverse("instances:set_remote_restart", args=[web.pk]), {"remote_restart": "policy"})
        self.assertEqual(focus.outside(), [])
        # one that is only for those that are added remembers no others
        self.groups("a", "b", "", was="Main", vms="chosen", room="")
        redundancy.tidy()
        self.assertEqual(set(Instance.objects.values_list("redundancy_group", flat=True)), {""})

    def test_a_host_taken_out_of_a_group(self):
        web = self.vms["web"]
        self.groups("a", "b", "b", vms="chosen", vm=[web.pk])
        self.groups("", "a", "b", was="Main", vms="chosen")
        web.refresh_from_db()
        self.assertEqual((web.remote_restart, web.redundancy_group), (None, ""))
        # one from before is given the group of its host
        Instance.objects.filter(pk=web.pk).update(remote_restart=True, compute=self.b)
        redundancy.tidy()
        web.refresh_from_db()
        self.assertEqual(web.redundancy_group, self.saved().redundancy[0]["id"])

    def test_a_rule_by_tag(self):
        self.guests = {self.a.pk: {"web": 4}}
        sap, web = Tag.objects.create(name="sap"), self.vms["web"]
        web.tags.add(sap)
        url = reverse("restart_rule", args=[self.cluster.pk])
        for sent in ({"scope": "tag", "tag": 999, "restart": "on"}, {"scope": "tag", "tag": sap.pk, "restart": "policy"}, {"scope": "tag", "tag": sap.pk, "restart": "x"}):
            self.client.post(url, sent)
            self.assertFalse(self.cluster.restart_rules.exists())
        self.client.post(url, {"scope": "tag", "tag": sap.pk, "restart": "off", "on_crash": "here", "pinned": "on"})
        hosts = [self.a]
        self.assertEqual([vm.name for vm in focus.staying(hosts)], ["web"])
        self.assertEqual([vm.name for vm in focus.restarted(hosts)], ["db"])
        self.assertEqual(focus.answers(hosts)[web.pk], focus.Answer(False, True, Cluster.HERE, "sap", hang="tell"))
        self.client.post(url, {"scope": "tag", "tag": sap.pk, "restart": "on", "on_crash": "here"})  # the tag's rule is changed
        self.assertEqual(focus.answers(hosts)[web.pk], focus.Answer(True, False, Cluster.HERE, "sap", group=Cluster.of(self.a).redundancy[0].get("id") or "All", hang="tell"))
        self.pool(room=False, everyone=False)
        self.assertEqual([vm.name for vm in focus.restarted(hosts)], ["web"])
        Instance.objects.filter(pk=web.pk).update(remote_restart=False, on_crash="away")  # its own word
        self.assertEqual(focus.answers(hosts)[web.pk], focus.Answer(False, False, "here", "", hang="tell"))
        Cluster.objects.update(crash_others=True)
        self.assertEqual({vm.name: answer for vm, answer in focus.crashing(Cluster.of(self.a), hosts)}, {"db": Cluster.HERE, "web": Cluster.HERE})
        self.client.post(url, {"delete": self.cluster.restart_rules.get().pk})
        self.assertFalse(self.cluster.restart_rules.exists())

    def test_a_start_counts_for_the_next_before_it_runs(self):
        self.guests = {self.a.pk: {"web": 8}, self.c.pk: {"y": 8}}
        spare.refuse_start(self.b, self.domain("one", 7))
        with self.assertRaises(OperationError):
            spare.refuse_start(self.b, self.domain("two", 6))  # alone it would do
        spare.refuse_start(self.b, self.domain("one", 7))  # itself again
        self.guests[self.b.pk] = {"one": 7}  # it runs: the promise is kept
        with self.assertRaises(OperationError):
            spare.refuse_start(self.b, self.domain("two", 6))
        self.guests[self.b.pk] = {}
        with patch("computes.spare.time.time", return_value=time.time() + 130):  # it never came
            spare.refuse_start(self.b, self.domain("two", 6))

    def test_the_page_and_the_line(self):
        BMC = [host.bmc_address for host in (self.a, self.b, self.c)]
        self.assertEqual(len(set(BMC)), 3)
        members = [self.a, self.b, self.c]
        self.assertEqual(availability.summary(Cluster.of(self.a), members), {"overbooked": False, "free": None, "all": 2, "ready": 2, "look": 0, "on": 2, "none": 0, "short": False})
        Instance.objects.filter(name="web").update(elsewhere={"hosts": {str(self.b.pk): [{"text": "no"}]}})
        Instance.objects.filter(name="db").update(remote_restart=False, pinned=True)
        vms = list(Instance.objects.select_related("compute").order_by("name"))
        self.assertEqual(list(availability.standing(vms).values()), ["stays", "look"])
        Compute.objects.filter(pk=self.a.pk).update(bmc_address="", loss={"stuck": ["web"], "all": 2})
        Loss.objects.create(compute=self.a, cluster=self.cluster, began=timezone.now(), steps=[[timezone.now().timestamp(), [{"text": "Something was done", "values": {}}]]])
        with patch("computes.inventory.tree", return_value={"active_cluster": self.cluster.pk, "physical_query": "x=1"}), patch("computes.views.read_hosts"):
            page = self.client.get(reverse("availability"))
        for text in ("No room for the VMs of every host", "1 of 2 VMs are in a redundancy group", "1 in no group", "1 not ready", "kvm1 has no BMC address", "Something was done"):
            self.assertContains(page, text)
        self.client.force_login(get_user_model().objects.create_user("plain"))
        self.assertNotEqual(self.client.get(reverse("availability")).status_code, 200)

    def test_any_host_of_a_pool(self):
        self.groups("a", "a", "a", mode="pool", name="Pool")
        self.assertEqual((self.saved().redundancy[0]["sides"], self.saved().failover), ([{"hosts": [self.a.pk, self.b.pk, self.c.pk]}], {"Pool": ["Pool"]}))
        where, web = Where(list(Compute.objects.order_by("name"))), Instance.objects.get(name="web")
        self.assertEqual((where.of(web), [*where.sides.values()], redundancy.lost_with(self.saved(), self.a)), ({self.b.pk, self.c.pk}, [[]], ({self.a.pk}, set(), False)))
        self.groups("a", "", "", mode="pool", name="Pool", was="Pool")
        self.assertEqual(len(self.saved().redundancy[0]["sides"][0]["hosts"]), 3)  # one host is no group
        # in no group nothing starts elsewhere by itself
        self.groups(was="Pool", delete="1")
        self.assertEqual((where.of(web) and Where(list(Compute.objects.order_by("name"))).of(web), list(focus.restarted([self.a]))), (set(), []))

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
        self.groups("a", "a", "b")
        self.rule("groups", "web", "db")
        Instance.objects.filter(name="web").update(compute=self.b)
        rules, web, db = Apart.read(), self.vms["web"].pk, self.vms["db"].pk
        self.assertEqual((rules.clashes(web, self.a.pk), rules.clashes(web, self.b.pk), rules.clashes(web, self.c.pk)), (1, 1, 0))
        self.assertEqual(neighbours(self.vms["db"], Compute.objects.get(pk=self.a.pk)), ["web"])
        self.assertEqual(neighbours(self.vms["db"], Compute.objects.get(pk=self.c.pk)), [])
        self.assertContains(self.client.get(reverse("attention")), "Together on one side, Main: A")
        self.assertEqual({vm.pk for row in broken() for vm in row["vms"]}, {web, db})

    def test_a_new_vm(self):
        self.guests = {self.a.pk: {"web": 4}, self.b.pk: {"x": 4}, self.c.pk: {"y": 1}}
        spare.refuse_new(self.a, 2048)
        with self.assertRaises(OperationError):
            spare.refuse_new(self.a, 12000)
        self.groups("a", "b", "b")
        self.rule("only", "web", where=["group-Main: A"])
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
        url = reverse("cluster_redundancy", args=[self.cluster.pk]) + "?group=All"
        self.enterContext(patch("computes.views.read_hosts"))
        for sent, kept in (("20", 20), ("2", 20), ("x", 20), ("241", 20), ("3", 3)):
            self.client.post(url, {"group_name": "All", "mode": "pool", "vms": "all", "lost_after": sent, "on_crash": "here", "on_hang": "tell", **{f"at-{host.pk}": "a" for host in (self.a, self.b, self.c)}})
            self.assertEqual(behaviour(Cluster.objects.get(pk=self.cluster.pk), self.a.pk).lost_after, kept)
        self.assertEqual(behaviour(Cluster.objects.get(pk=self.cluster.pk), self.a.pk).on_crash, "here")

    def test_one_that_stays_is_left(self):
        Instance.objects.filter(name="db").update(remote_restart=False)
        self.assertEqual(list(self.queued()), ["web"])

    def test_capacity_scaling_takes_only_those_asked_for(self):
        self.pool(room=False, everyone=False)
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

    def test_a_host_of_another_group_is_away_too(self):
        sample = HostSample.objects.create(compute=self.c, online=False)
        HostSample.objects.filter(pk=sample.pk).update(at=timezone.now())
        self.down.add(self.c.pk)
        self.pool(room=False, sides=[{"hosts": [self.a.pk, self.b.pk]}])  # it is in none
        with patch("computes.rescue.lost.lost_since", side_effect=lambda host: timezone.now() - timedelta(minutes=5) if host.pk in self.down else None):
            self.assertEqual(self.queued().get("web"), self.b.pk)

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
        StartOrder.objects.filter(place=1).update(agent=True)
        self.a.refresh_from_db()
        Compute.objects.filter(pk=self.a.pk).update(rescue={**self.a.rescue, "agents": [self.vms["db"].pk]})
        with patch("computes.rescue.timezone.now", return_value=now + timedelta(seconds=61)), patch("computes.frozen.answers", return_value=False):
            self.assertTrue(rescue.step_all())  # its guest is not up yet
        self.assertEqual(Operation.objects.count(), 1)
        with patch("computes.rescue.timezone.now", return_value=now + timedelta(seconds=61)), patch("computes.frozen.answers", return_value=True):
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
        sides = [{"hosts": [self.a.pk, self.b.pk]}, {"hosts": [self.c.pk]}]
        groups = [{"name": "Main", "mode": "spread", "same": False, "both": False, "everyone": True, "sides": sides}]
        Cluster.objects.update(redundancy=groups, failover=redundancy.derive(groups)[1])
        redundancy.tidy()
        self.c.refresh_from_db()
        with patch("computes.lost._others", return_value=([self.c], {self.c.pk: 9 * GIB})):
            self.assertEqual(self.queued(), {"web": self.c.pk, "db": self.c.pk})

    def test_a_and_b_are_lost(self):
        sample = HostSample.objects.create(compute=self.b, online=False)
        HostSample.objects.filter(pk=sample.pk).update(at=timezone.now() - timedelta(minutes=5))
        self.down.add(self.b.pk)
        groups = [{"name": "Main", "mode": "spread", "same": False, "both": False, "everyone": True, "sides": [{"hosts": [host.pk]} for host in (self.a, self.b, self.c)]}]
        Cluster.objects.update(redundancy=groups, failover=redundancy.derive(groups)[1])
        redundancy.tidy()
        self.c.refresh_from_db()
        with patch("computes.lost._others", return_value=([self.c], {self.c.pk: 9 * GIB})):
            self.assertEqual(self.queued(), {})  # an administrator says so
            self.assertIn("A and B", str(Loss.objects.get(compute=self.a).steps))
            groups[0]["both"] = True
            Cluster.objects.update(redundancy=groups)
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

    def test_the_history(self):
        self.queued()
        loss = Loss.objects.get()
        said = [message[0]["text"] if message else job.kind for _at, message, job in rescue.history(loss)]
        self.assertEqual(said[0], "Taken for lost: no answer for %(minutes)s minutes")
        self.assertEqual(said.count("instance.start_elsewhere"), 2)
        self.assertIsNone(loss.ended)
        HostSample.objects.create(compute=self.a, online=True)
        self.down.clear()
        rescue.step_all()
        loss.refresh_from_db()
        self.assertIsNotNone(loss.ended)
        self.assertIn("answers again", loss.steps[-1][1][0]["text"])

    def test_the_vms_move_back(self):
        Cluster.objects.update(failback=True)
        self.queued()
        for op in Operation.objects.all():
            op.claims.all().delete()
        Operation.objects.update(state=Operation.SUCCEEDED, finished_at=timezone.now())
        for vm in self.vms.values():
            LostStart.objects.create(uuid=vm.uuid, name=vm.name, source=self.a, target=self.b)
        Instance.objects.update(compute=self.b)
        HostSample.objects.create(compute=self.a, online=True)
        self.down.clear()
        rescue.step_all()
        self.assertTrue(Compute.objects.get(pk=self.a.pk).maintenance)  # not at once
        later = timezone.now() + timedelta(minutes=11)
        with patch("computes.lost.clear_copy") as clear, patch("computes.rescue.timezone.now", return_value=later), patch("operations.utils.concurrency", return_value=4):
            rescue.step_all()
            self.assertEqual(clear.call_count, 2)
        op = Operation.objects.get(kind="host.bring_back")
        self.assertEqual(op.params["moves"], [[self.vms["web"].pk, self.b.pk], [self.vms["db"].pk, self.b.pk]])
        self.assertFalse(Compute.objects.get(pk=self.a.pk).maintenance)
        self.assertEqual(Compute.objects.get(pk=self.a.pk).rescue, {})

    def test_the_vms_do_not_move_back_over_an_old_copy(self):
        Cluster.objects.update(failback=True)
        self.queued()
        LostStart.objects.create(uuid="u-web", name="web", source=self.a, target=self.b)
        HostSample.objects.create(compute=self.a, online=True)
        self.down.clear()
        rescue.step_all()
        with patch("computes.lost.clear_copy", side_effect=OperationError("it runs here")), patch("computes.rescue.timezone.now", return_value=timezone.now() + timedelta(minutes=11)):
            rescue.step_all()
        self.assertTrue(Compute.objects.get(pk=self.a.pk).maintenance)
        self.assertFalse(Operation.objects.filter(kind="host.bring_back").exists())
        self.assertIn("could not be removed", self.told[-1])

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
        for vm in ({"on_crash": "here"}, {"remote_restart": False}):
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
        self.pool(room=False, everyone=False)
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
        self.pool(room=False, everyone=False)
        with patch.object(Instance, "proxy", MagicMock(**{"instance.state.return_value": [5, 3]})), self.assertRaises(OperationError):
            rescue.refuse_stale(vm)


class FrozenTests(Fixture):
    def setUp(self):
        super().setUp()
        self.now, self.done, self.answer, self.told = timezone.now(), {"u-web": 5, "u-db": 5}, {"web": True, "db": True}, []
        self.enterContext(patch("computes.frozen.work", side_effect=lambda host: self.done if host.pk == self.a.pk else {}))
        self.asked = self.enterContext(patch("computes.frozen.answers", side_effect=lambda vm: self.answer[vm.name]))
        self.enterContext(patch("computes.frozen.alert", side_effect=lambda *said, **more: self.told.append((more["vm"].name, more.get("resolved", False)))))
        self.enterContext(patch.object(Compute, "proxy", MagicMock()))

    def go(self, minutes=1):
        cluster = Cluster.objects.get(pk=self.cluster.pk)
        hosts = focus.members(cluster)
        frozen.look(cluster, hosts, focus.crashing(cluster, hosts), self.now)
        self.now += timedelta(minutes=minutes)
        self.done["u-db"] += 1  # this one works

    def test_one_that_is_quiet_and_does_not_answer(self):
        self.go()
        self.answer["web"] = False
        for _look in range(6):
            self.go()
        self.assertEqual(self.told, [("web", False)])
        self.go()
        self.assertEqual(len(self.told), 1)
        self.done["u-web"] += 1
        self.go()
        self.assertEqual(self.told[1:], [("web", True)])

    def test_one_that_works_or_answers_or_never_did(self):
        self.go()
        self.asked.reset_mock()
        self.answer["db"] = False
        for _look in range(8):
            self.go()
        self.assertEqual({call.args[0].name for call in self.asked.call_args_list}, {"web"})  # db works, and is not even asked
        Cluster.objects.update(restarts={})
        self.answer = {"web": False, "db": False}
        for _look in range(8):
            self.go()
        self.assertEqual(self.told, [])  # the agent may just not be there

    def test_it_is_started_again_once_an_hour(self):
        Cluster.objects.update(on_hang=Cluster.RESTART)
        self.go()
        self.answer["web"] = False
        for _look in range(7):
            self.go()
        op = Operation.objects.get()
        self.assertEqual((op.kind, self.told), ("instance.restart_frozen", []))
        op.claims.all().delete()
        Operation.objects.update(state=Operation.SUCCEEDED, finished_at=self.now)
        self.done["u-web"] = 1
        for _look in range(8):
            self.go()
        self.assertEqual((Operation.objects.count(), self.told), (1, [("web", False)]))

    def test_the_job(self):
        kind, vm = get_kind("instance.restart_frozen"), MagicMock()
        vm.proxy.get_status.return_value = 1
        with patch("computes.frozen.refuse_alive", side_effect=OperationError("it answers")), self.assertRaises(OperationError):
            kind.check(vm)
        with patch("computes.frozen.refuse_alive"):
            kind.check(vm)
        proxy = MagicMock()
        kind.power(proxy)
        self.assertEqual([call[0] for call in proxy.method_calls], ["force_shutdown", "start"])

    def test_what_a_host_tells(self):
        dom, host = MagicMock(**{"UUIDString.return_value": "u"}), MagicMock()
        host.connection.getAllDomainStats.return_value = [(dom, {"block.0.rd.reqs": 2, "block.0.wr.reqs": 3, "block.0.rd.bytes": 99, "net.0.tx.pkts": 4, "net.0.rx.pkts": 99})]
        self.assertEqual(WORK(host), {"u": 9})


class TryTests(Fixture):
    def test_a_try_with_one_vm(self):
        self.guests = {self.a.pk: {"web": 4}}
        proxy, op = MagicMock(**{"get_status.return_value": 1}), SimpleNamespace(params={"instance": self.vms["web"].pk, "target": self.b.pk, "source": self.a.pk}, intent={"compute": self.a.pk, "target_name": "kvm2"})
        kind = get_kind("instance.try_elsewhere")
        with patch.object(Instance, "proxy", proxy), patch("computes.reach.Reach.refusal", return_value=None), patch("instances.jobs.MigrateInstance.run") as move:
            with patch("computes.elsewhere.ask", return_value={self.vms["web"].pk: [{"text": "no disk", "values": {}}]}), self.assertRaises(OperationError):
                kind.run(op, MagicMock())
            proxy.force_shutdown.assert_not_called()
            with patch("computes.elsewhere.ask", return_value={self.vms["web"].pk: []}):
                kind.run(op, MagicMock())
                self.assertEqual((proxy.force_shutdown.call_count, move.call_count, proxy.start.call_count), (1, 1, 1))
                move.side_effect, proxy.get_status.return_value = OperationError("no"), 5
                with self.assertRaises(OperationError):
                    kind.run(op, MagicMock())
                self.assertEqual(proxy.start.call_count, 2)  # it stays, and runs again
        self.a.refresh_from_db()
        self.assertEqual([(row["good"], row["vm"], row["target"]) for row in self.a.drills], [(False, "web", "kvm2"), (True, "web", "kvm2")])

    def test_the_form(self):
        url, web = reverse("try_failover", args=[self.a.pk]), self.vms["web"]
        with patch("computes.availability.jobs.submit") as submit:
            self.client.post(url, {"vm": web.pk, "target": self.b.pk, "name": "wrong"})
            submit.assert_not_called()
            submit.return_value.pk = "00000000-0000-4000-8000-000000000001"
            self.client.post(url, {"vm": web.pk, "target": self.b.pk, "name": "web", "submission_key": "k" * 12})
            self.assertEqual(submit.call_args.args[2], {"instance": web.pk, "source": self.a.pk, "target": self.b.pk})

    def test_the_drill(self):
        with patch("computes.bmc.state", return_value="on"), patch("computes.rescue.reached_by", side_effect=lambda peer, host: None if peer.name == "kvm3" else True):
            rows = availability.drill(self.a, self.cluster, [self.b, self.c])
        self.assertEqual([good for good, _text in rows], [True, True, True])
        self.assertIn("kvm2", rows[1][1])
        with patch("computes.bmc.state", side_effect=OperationError("no answer")), patch("computes.rescue.reached_by", return_value=None), patch("computes.bmc.alert"):
            self.assertEqual([good for good, _text in availability.drill(self.a, self.cluster, [self.b])], [False, False, False])


class BmcTests(Fixture):
    def test_it_is_asked_all_the_time(self):
        told = []
        with patch("computes.bmc.alert", side_effect=lambda *said, **more: told.append(more["resolved"])):
            with patch("computes.bmc.state", side_effect=OperationError("refuses the login")):
                bmc.look(self.a)
                bmc.look(self.a)
            self.assertEqual([host.name for host in bmc.failing()], ["kvm1"])
            self.assertContains(self.client.get(reverse("attention")), "refuses the login")
            Compute.objects.filter(pk=self.a.pk).update(bmc_address="192.0.2.77")  # another one: not asked yet
            self.assertEqual(bmc.failing(), [])
            Compute.objects.filter(pk=self.a.pk).update(bmc_address=self.a.bmc_address)
            with patch("computes.bmc.state", return_value="on"):
                bmc.look(self.a)
        self.assertEqual(told, [False, True])
        Compute.objects.filter(pk=self.b.pk).update(bmc_address=self.a.bmc_address)
        self.assertEqual([host.name for host in bmc.failing()], ["kvm1", "kvm2"])


class HeartbeatTests(TestCase):
    def test_the_outside_monitor(self):
        for url, fine in (("https://hc.example/ping/1", True), ("ftp://x/y", False), ("https://", False), ("nothing", False)):
            self.assertIs(heartbeat.valid(url), fine)
        AppSettings.objects.filter(key="HEARTBEAT_URL").update(value="https://hc.example/ping/1")
        self.addCleanup(setattr, app_settings, "HEARTBEAT_URL", "")
        with patch.dict(heartbeat._last, {"at": 0.0, "failed": False}), patch("operations.heartbeat.call", side_effect=OSError("down")) as call, self.assertLogs("operations.heartbeat"):
            heartbeat.run()
            heartbeat.run()  # not again so soon
            call.assert_called_once_with("https://hc.example/ping/1")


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

    def test_another_file_of_the_same_name(self):
        self.files["kvm1"] = {"/nfs/web.qcow2": (1, "nfs", 7), "/nfs/db.qcow2": (1, "xfs", 8)}
        self.files["kvm2"] = {"/nfs/web.qcow2": (1, "nfs", 9), "/nfs/db.qcow2": (1, "nfs", 9)}
        self.files["kvm3"] = {"/nfs/web.qcow2": (1, "nfs", 7)}
        self.assertEqual(self.look(), {"web": True, "db": True})  # db's own numbers are of a local disk: nothing to compare
        web = Instance.objects.get(name="web")
        self.assertIn("another file", web.elsewhere["hosts"][str(self.b.pk)][0]["text"])
        self.assertEqual((web.elsewhere["hosts"][str(self.c.pk)], web.elsewhere["files"]), ([], {"/nfs/web.qcow2": 7}))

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


class SeveralGroupsTests(RuleFixture):
    """Two hosts in two groups: one keeps room for its VM, the other takes what is left."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch("computes.views.read_hosts"))
        for host in (self.a, self.b, self.c):
            HostSample.objects.create(compute=host, online=True, cores=8, ram=self.size << 30)
        self.vms["low"] = self.vm("low", self.a, 4)
        self.guests = {self.a.pk: {"web": 4, "db": 4, "low": 4}}
        self.groups("a", "b", "", name="Must", vms="chosen", vm=[self.vms["web"].pk])
        self.groups("b", "a", "", name="May", mode="standby", vms="chosen", vm=[self.vms["low"].pk], room="", on_crash="here", on_hang="restart", lost_after="5", failback="on")
        self.must, self.may = (group["id"] for group in self.saved().redundancy)

    def in_(self, name):
        return focus.answers([self.a])[self.vms[name].pk].group

    def test_each_has_its_vms_and_rules(self):
        said = focus.answers([self.a])
        self.assertEqual([(self.in_(name), said[self.vms[name].pk].on) for name in ("web", "low", "db")], [(self.must, True), (self.may, True), ("", False)])
        self.assertEqual([(said[self.vms[name].pk].crash, said[self.vms[name].pk].hang) for name in ("web", "low", "db")], [("first", "tell"), ("here", "restart"), ("", "tell")])
        self.assertEqual((behaviour(self.saved(), self.a.pk).lost_after, behaviour(self.saved(), self.a.pk).failback), (5, True))  # the shortest, for the host is off then
        self.assertEqual(Compute.objects.get(pk=self.a.pk).host_groups, ["Must: A", "May: B"])
        hosts = focus.members(self.saved())
        where = Where(hosts)
        self.assertEqual([where.of(vm) for vm in Instance.objects.order_by("name")], [{self.b.pk}] * 3)
        # low is where its group stands by, though the host runs the VMs of the other
        self.assertEqual(redundancy.standing_by(self.saved()), set())
        rules = Apart.read()
        self.assertEqual([rules.clashes(self.vms["low"].pk, host.pk) for host in (self.a, self.b, self.c)], [1, 0, 1])
        self.assertEqual([rules.clashes(self.vms["web"].pk, host.pk) for host in (self.a, self.b, self.c)], [0, 0, 1])

    def test_room_is_only_for_the_group_that_keeps_it(self):
        hosts = [self.a, self.b]
        self.assertEqual([[host.pk for host in team] for team in spare.rooms(self.saved(), focus.members(self.saved()))], [[self.a.pk, self.b.pk]])
        rules = spare.Rules(hosts)
        self.assertEqual(rules.home, {"u-web": self.must})
        spare.refuse_new(self.b, 11 << 10)  # 16 less 1 for the host and 4 for web: low has no part in it
        for choice in ("no", self.may):
            with self.assertRaises(OperationError):
                spare.refuse_new(self.b, 12 << 10, choice)
        here = self.client.get(reverse("host_room", args=[self.b.pk])).json()["here"]
        self.assertEqual((here["group"], here["no"], here["inside"]), ("Must", 11 * GIB, {self.must: here["inside"]["yes"], "yes": here["inside"]["yes"]}))
        # after a crash one without kept room does not take it either
        self.guests[self.b.pk] = {"full": 9}
        self.assertEqual([spare.takes(self.b, f"u-{name}", 4 * GIB) for name in ("web", "low")], [True, False])

    def test_the_kept_ones_get_their_room_first_when_a_host_is_lost(self):
        from computes import lost

        self.assertEqual(focus.roomy([self.a]), {self.vms["web"].pk})
        vms = list(Instance.objects.filter(name__in=("web", "low")).order_by("name"))
        with patch.object(lost, "stays", return_value=None):
            rows = lost.outlook(vms, {vm.uuid for vm in vms}, [self.b], {self.b.pk: 5 * GIB}, None, alive=False, first=[focus.roomy([self.a])], where=Where([self.a, self.b]).of)
        self.assertEqual({vm.name: vm.goes for vm in rows}, {"web": "kvm2", "low": None})

    def test_a_vm_changes_its_group(self):
        url = reverse("instances:set_remote_restart", args=[self.vms["low"].pk])
        self.client.post(url, {"remote_restart": f"in-{self.must}"})
        self.assertEqual(self.in_("low"), self.must)
        self.client.post(url, {"remote_restart": "in-nothing"})
        self.assertEqual(self.in_("low"), self.must)
        # chosen in the other group's form it leaves this one
        self.groups("b", "a", "", name="May", was="May", mode="standby", vms="chosen", vm=[self.vms["low"].pk, self.vms["db"].pk], room="")
        self.assertEqual([self.in_(name) for name in ("web", "low", "db")], [self.must, self.may, self.may])
        self.client.post(reverse("redundancy_leave", args=[self.cluster.pk, self.vms["db"].pk]))
        self.assertEqual(self.in_("db"), "")
        # a new VM, and a rule
        focus.start_as(Instance.objects.get(name="db"), self.may)
        self.assertEqual(self.in_("db"), self.may)
        self.client.post(reverse("redundancy_leave", args=[self.cluster.pk, self.vms["db"].pk]))
        sap = Tag.objects.create(name="sap")
        self.vms["db"].tags.add(sap)
        self.client.post(reverse("restart_rule", args=[self.cluster.pk]), {"scope": "tag", "tag": sap.pk, "restart": f"in-{self.may}"})
        self.assertEqual(self.in_("db"), self.may)
        self.groups(was="May", delete="1")
        self.assertEqual((self.in_("db"), self.in_("low"), self.cluster.restart_rules.get().group), (self.must, "", ""))

    def test_one_group_at_most_has_all(self):
        self.groups("a", "b", "", name="May", was="May", room="")
        self.assertEqual([self.in_(name) for name in ("web", "low", "db")], [self.must, self.may, self.may])  # all but those of the other
        self.assertContains(self.groups("a", "b", "", name="Must", was="Must"), "already has all VMs on kvm1, kvm2")
        self.client.post(reverse("redundancy_leave", args=[self.cluster.pk, self.vms["db"].pk]))
        self.assertIs(Instance.objects.get(name="db").remote_restart, False)
        self.assertContains(self.groups("a", "c", "b", name="May", was="May", room="", vms="chosen"), "DR site of one group")

    def test_the_pages(self):
        with patch("computes.views.read_hosts"):
            page = self.client.get(reverse("availability") + f"?site={self.cluster.datacenter}&customer=&cluster=lab").content.decode()
            only = self.client.get(reverse("cluster_redundancy", args=[self.cluster.pk]) + "?group=May&only=vms").content.decode()
            vm = self.client.get(reverse("cluster_redundancy", args=[self.cluster.pk])).content.decode()
        self.assertEqual((page.count('class="card rg-card"'), page.count("/leave/"), page.count("/join/")), (5, 3, 4))  # with the form of the drags
        self.assertIn("now in Must", only)
        self.assertRegex(only, rf'value="{self.vms["low"].pk}" checked')
        self.assertIn(f'name="at-{self.a.pk}" value="a"', vm)  # a new one begins with the hosts of the first

    def test_what_if_and_the_pool(self):
        from computes import pool, what_if

        with patch.object(pool, "load", return_value={host.pk: {"size": 16 * GIB, "cpus": 8, "on": {f"u-{name}": (size * GIB, 2) for name, size in self.guests.get(host.pk, {}).items()}, "off": {}} for host in (self.a, self.b)}):
            stands = what_if.read(self.saved(), [self.a, self.b], pool.load([]))
            rows = pool.account(self.saved(), [self.a, self.b])["rows"]
        self.assertEqual([len(stand.redundant) for stand in stands], [2, 0])
        self.assertEqual([row["group"] for row in rows], ["Must, May"] * 2)
        self.assertEqual(rows[1]["memory"]["kept"], 4 * GIB)
        self.assertEqual(pool.conflicts(self.saved(), [self.a, self.b], {"rows": []}), [])

    def test_the_vms_go_home_as_their_group_wants(self):
        Compute.objects.filter(pk=self.a.pk).update(maintenance_since=timezone.now(), rescue={"back": 1})
        Instance.objects.filter(name__in=("web", "low")).update(compute=self.b)
        self.a.refresh_from_db()
        with patch("computes.jobs.brought_away", return_value=[(self.vms[name].pk, self.b.pk) for name in ("web", "low")]), patch.object(rescue, "_user", return_value=self.boss), patch.object(rescue.jobs, "submit") as submit:
            rescue._move_back(self.saved(), self.a)
        self.assertEqual(submit.call_args.args[2]["moves"], [(self.vms["low"].pk, self.b.pk)])
        self.assertIsNone(Compute.objects.get(pk=self.a.pk).maintenance_since)

    def test_the_room_with_all_groups_counted(self):
        with patch("computes.views.read_hosts"):
            seen = redundancy.picture(self.saved(), focus.members(self.saved()))
        rows = {host.name: ([(name, size >> 20) for name, size in host.parts], [(name, size >> 20, over) for name, size, over in host.want], host.mem_free >> 20) for host in seen["together"]}
        self.assertEqual(rows, {"kvm1": ([], [], 3), "kvm2": ([("Must", 4)], [("May", 4, False)], 11)})
        self.assertEqual([(vm.name, [name for _key, name in vm.choices]) for vm in seen["outsiders"]], [("db", ["Must", "May"])])

    def test_a_vm_is_moved_between_groups(self):
        def go(name, vm, group=""):
            with patch("computes.views.read_hosts"):
                return self.client.post(reverse(name, args=[self.cluster.pk, self.vms[vm].pk]), {"group": group}, follow=True)

        self.assertContains(go("redundancy_join", "low", self.must), "low is in Must now.")
        self.assertEqual(self.in_("low"), self.must)
        go("redundancy_join", "db", self.may)
        self.assertEqual(self.in_("db"), self.may)
        self.assertContains(go("redundancy_join", "db", "gone"), "no longer there")
        self.guests = {self.a.pk: {"web": 4, "low": 4, "db": 7}, self.b.pk: {"other": 3}}
        self.assertContains(go("redundancy_join", "db", self.must), "has none on the other hosts for: db")
        self.assertEqual(self.in_("db"), self.may)
        self.assertContains(go("redundancy_leave", "db"), "db is no longer in May.")
        # one that a rule puts in is left out by its own word
        from computes.models import RestartRule

        RestartRule.objects.create(cluster=self.cluster, vm_groups=[[self.cluster.pk, "Web"]], restart=True, group=self.may)
        Instance.objects.filter(name="db").update(vm_group="Web")
        self.assertEqual(self.in_("db"), self.may)
        go("redundancy_leave", "db")
        self.assertEqual(self.in_("db"), "")

    def test_no_room_offers_the_other_choice(self):
        self.guests[self.a.pk]["db"] = 14
        url = reverse("cluster_redundancy", args=[self.cluster.pk]) + "?group=Must&only=vms"
        hidden = '<div hidden><h2 class="rg-heading">Room for the VMs</h2>'
        with patch("computes.views.read_hosts"):
            self.assertContains(self.client.get(url), hidden)
            page = self.client.post(url, {"group_name": "Must", "mode": "spread", f"at-{self.a.pk}": "a", f"at-{self.b.pk}": "b", "vms": "chosen", "vm": [self.vms["web"].pk, self.vms["db"].pk], "room": "on",
                                          "on_crash": "first", "on_hang": "tell", "lost_after": "15"})
        self.assertContains(page, "There is no room for the VMs")
        self.assertNotContains(page, hidden)

    def test_the_api(self):
        rows = self.client.get("/api/v1/redundancy/").json()
        self.assertEqual([(row["name"], row["keeps_room"], row["lost_after"], [vm["name"] for vm in row["vms"]], [[host["name"] for host in side["hosts"]] for side in row["sides"]]) for row in rows],
                         [("Must", True, 15, ["web"], [["kvm1"], ["kvm2"]]), ("May", False, 5, ["low"], [["kvm2"], ["kvm1"]])])

        def change(what, *vms):
            return self.client.post(f"/api/v1/redundancy/{self.may}/{what}/", {"instances": [getattr(vm, "pk", vm) for vm in vms]}, content_type="application/json")

        self.assertEqual([vm["name"] for vm in change("add", self.vms["db"], self.vms["web"]).json()["vms"]], ["db", "low", "web"])
        self.assertEqual([vm["name"] for vm in change("remove", self.vms["db"], self.vms["low"]).json()["vms"]], ["web"])
        self.assertEqual((change("add", 99999).status_code, change("add").status_code, self.client.get("/api/v1/redundancy/none/").status_code), (400, 400, 404))
        self.client.force_login(get_user_model().objects.create_user("plain"))
        self.assertEqual((self.client.get("/api/v1/redundancy/").status_code, change("add", self.vms["db"]).status_code), (403, 403))
