import time
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.urls import reverse
from django.utils import timezone

from computes import focus, pool, spare
from computes.balance import Room, spread
from computes.models import Cluster, Compute, Tag
from instances.models import Instance, SavedConfig
from operations.utils import words
from vrtManager.util import OperationError

from .test_rescue import GIB, XML, Fixture


class PoolTests(Fixture):
    """Hosts of 16 GiB and 8 CPUs; web and db, 4 GiB each, are on at kvm1."""

    def mode(self, mode, **more):
        Cluster.objects.filter(pk=self.cluster.pk).update(pool={"mode": mode, **more})

    def alone(self):
        Cluster.objects.filter(pk=self.cluster.pk).update(redundancy=[], failover={})

    def test_what_is_on_is_counted(self):
        self.alone()
        spare.refuse_start(self.a, self.domain("large", 15))  # it only tells
        self.mode("running")
        with self.assertRaises(OperationError) as refused:
            spare.refuse_start(self.a, self.domain("large", 8))
        self.assertEqual((refused.exception.values["left"], refused.exception.values["host"]), ("7.0", "kvm1"))
        spare.refuse_start(self.a, self.domain("large", 7))
        with self.assertRaises(OperationError):  # it is promised its room before it runs
            spare.refuse_start(self.a, self.domain("small", 1))
        with patch("computes.pool.time.time", return_value=time.time() + 130):
            spare.refuse_start(self.a, self.domain("small", 1))
        spare.refuse_start(self.a, self.domain("web", 4))  # itself again

    def test_those_that_are_off_are_counted_too(self):
        self.alone()
        self.vm("off", self.a, 6)
        self.mode("running")
        spare.refuse_new(self.a, 6 * 1024)
        self.mode("all")
        with self.assertRaises(OperationError):
            spare.refuse_new(self.a, 2 * 1024)
        spare.refuse_new(self.a, 1024)
        spare.refuse_start(self.a, self.domain("off", 6))  # it is in the account already
        off = Instance.objects.get(name="off")
        with self.assertRaises(OperationError):
            pool.refuse_more(off, 8 * GIB)
        pool.refuse_more(off, 7 * GIB)

    def test_what_is_left_to_the_hosts_and_processors(self):
        self.alone()
        self.mode("running", own=6, cpu=1)
        with self.assertRaises(OperationError):
            spare.refuse_new(self.a, 3 * 1024)
        spare.refuse_new(self.a, 2 * 1024, cpus=4)  # of 8, web and db have 2 each
        with self.assertRaises(OperationError) as refused:
            spare.refuse_new(self.a, 1024, cpus=5)
        self.assertIn("vCPUs", refused.exception.args[0])
        self.mode("running", cpu=0)
        spare.refuse_new(self.a, 1024, cpus=500)

    def test_a_group_keeps_room_beside_all_others(self):
        """The room of the group is taken from the same account: what is off outside it counts against it as well."""
        self.assertEqual(spare.lacking([self.a, self.b, self.c]), [])
        for host in (self.b, self.c):
            Instance.objects.filter(pk=self.vm(f"off-{host.name}", host, 13).pk).update(remote_restart=False)
        self.assertEqual(spare.lacking([self.a, self.b, self.c]), [])
        self.mode("all")
        self.cluster.refresh_from_db()
        self.assertEqual([host.name for host in spare.lacking([self.a, self.b, self.c])], ["kvm1"])
        found = pool.account(self.cluster, focus.members(self.cluster))
        self.assertEqual([round(row["memory"]["off"] / GIB) for row in found["rows"]], [0, 13, 13])
        self.assertIn("All", words(pool.conflicts(self.cluster, focus.members(self.cluster), found)[0]))

    def test_the_sum_does_not_give_the_same_room_twice(self):
        """Each host may be filled alone, but not all of them: web and db need 8 GiB somewhere."""
        self.cluster.refresh_from_db()
        found = pool.account(self.cluster, focus.members(self.cluster))
        self.assertEqual([round(row["memory"]["kept"] / GIB) for row in found["rows"]], [0, 0, 0])
        self.assertEqual((round(found["total"]["memory"]["kept"] / GIB), round(found["total"]["memory"]["free"] / GIB)), (8, 29))

    def test_a_tag_or_a_group_does_not_take_the_room(self):
        self.pool(everyone=False)
        tag = Tag.objects.create(name="prod")
        big = self.vm("big", self.a, 7)
        self.guests = {self.a.pk: {"big": 7}, self.b.pk: {"x": 12}, self.c.pk: {"y": 12}}
        self.cluster.refresh_from_db()
        url = reverse("restart_rule", args=[self.cluster.pk])
        self.client.post(url, {"scope": "tag", "tag": tag.pk, "restart": "on"})
        self.client.post(reverse("instances:bulk_tag"), {"action": "tag_add", "tag": "prod", "vm": [big.pk]})
        self.assertFalse(big.tags.exists())
        self.cluster.restart_rules.all().delete()
        self.client.post(reverse("instances:bulk_tag"), {"action": "tag_add", "tag": "prod", "vm": [big.pk]})
        self.assertTrue(big.tags.exists())
        page = self.client.post(url, {"scope": "tag", "tag": tag.pk, "restart": "on"}, follow=True)
        self.assertFalse(self.cluster.restart_rules.exists())
        self.assertContains(page, "would not all fit on the others")

    def test_the_page_its_settings_and_health(self):
        self.vm("off", self.a, 9)
        address = pool.address(self.cluster)
        page = self.client.get(address)
        self.assertContains(page, "kvm1: its VMs that are off cannot all be started, 2.0 GiB of memory is missing")
        settings = reverse("resource_settings", args=[self.cluster.pk])
        self.client.post(settings, {"pool_mode": "all", "pool_own": "0", "pool_cpu": "4"})
        self.assertEqual(Cluster.objects.get(pk=self.cluster.pk).pool, {})
        self.assertRedirects(self.client.post(settings, {"pool_mode": "all", "pool_own": "2", "pool_cpu": "1,5"}), address, fetch_redirect_response=False)
        self.assertEqual(Cluster.objects.get(pk=self.cluster.pk).pool, {"mode": "all", "own": 2, "cpu": 1.5, "disk": 0})
        with patch("computes.pool._volumes", return_value=[{"name": "vm", "where": "nas:/vm", "capacity": 10 * 2**30, "used": 5 * 2**30, "promised": 15 * 2**30}]), patch("computes.pool.close_old_connections"), \
                patch("computes.pool.ThreadPoolExecutor") as threads:
            threads.return_value.__enter__.return_value.map = map
            pool.look(Cluster.objects.get(pk=self.cluster.pk))
        self.assertContains(self.client.get(address), "its disks may grow to 5 GiB more than it holds")
        (row,) = pool.failing()  # storage that is promised twice is usual: only the page tells
        self.assertEqual([words(one) for one in row["wrong"]], ["kvm1: 3.0 GiB of memory more is given to VMs than it has"])
        self.assertContains(self.client.get(reverse("attention")), "3.0 GiB of memory more is given")

    def test_plans_go_by_what_the_pool_has(self):
        """Balancing and emptying a host never plan what would be refused then."""
        room = Room({1: 100, 2: 100}, {2: 3})
        self.assertEqual(spread({1: (0, 0), 2: (0, 0)}, [("a", 10, 4, True, {2})], room, {1: (100, 8), 2: (100, 8)})[0], {})
        self.assertEqual(spread({1: (0, 0), 2: (0, 0)}, [("a", 10, 2, True, {2}), ("b", 10, 2, True, {2})], room, {1: (100, 8), 2: (100, 8)})[0], {"a": 2})
        self.assertEqual((room[2], room.cores), (100, {2: 3}))  # as it was
        off = self.vm("off", self.a, 6)
        vms = list(Instance.objects.filter(compute=self.a))
        for vm in vms:
            vm.info = [5 if vm == off else 1, 4 * GIB, 4 * GIB, 2]
        hosts = {self.a.pk: self.a}
        self.a.shown_capacity = {"cpus": 8}

        def left(leaving=False):
            found = pool.for_plans(hosts, vms, {self.a.pk: 8 * GIB}, leaving)
            return found[self.a.pk] // GIB, found.cores.get(self.a.pk)
        self.assertEqual(left(), (8, None))
        self.mode("running", own=2)
        self.assertEqual(left(), (6, 28))
        self.mode("all", own=2, cpu=1)
        self.assertEqual((left(), left(leaving=True)), ((0, 4), (6, 4)))

    def test_a_host_in_maintenance_gives_its_vms_away(self):
        """Those that are off on the other host do not hold them up: they come back."""
        self.alone()
        self.vm("off", self.b, 12)
        self.mode("all")
        web = self.vms["web"]
        with patch.object(Instance, "proxy", MagicMock(instance=self.domain("web", 4))):
            with self.assertRaises(OperationError):
                spare.refuse_move(web, self.b)
            Compute.objects.filter(pk=self.a.pk).update(maintenance_since=timezone.now())
            spare.refuse_move(Instance.objects.get(pk=web.pk), self.b)

    def test_the_share_of_a_vm_group(self):
        self.alone()
        Instance.objects.filter(name="web").update(vm_group="Example AB")
        Instance.objects.filter(name="db").update(vm_group="Example AB / Data")
        url = reverse("resource_share", args=[self.cluster.pk])
        self.client.post(url, {"group": "Nobody", "memory": "10", "cpus": "0"})
        self.assertEqual(Cluster.objects.get(pk=self.cluster.pk).shares, {})
        self.client.post(url, {"group": "Example AB", "memory": "10", "cpus": "0"})
        self.cluster.refresh_from_db()
        self.assertEqual(self.cluster.shares, {"Example AB": {"memory": 10.0, "cpus": 0}})
        self.assertEqual({key: value // GIB for key, value in pool.shares(self.cluster)["Example AB"].items() if key in ("memory", "most")}, {"memory": 8, "most": 10})
        spare.refuse_new(self.b, 2 * 1024, group="Example AB / New")
        with self.assertRaises(OperationError) as refused:
            spare.refuse_new(self.b, 3 * 1024, group="Example AB / New")
        self.assertEqual(refused.exception.values["left"], "2.0")
        spare.refuse_new(self.b, 3 * 1024, group="Example ABC")
        spare.refuse_new(self.b, 3 * 1024)
        pool.refuse_more(Instance.objects.get(name="web"), 6 * GIB)
        with self.assertRaises(OperationError):
            pool.refuse_more(Instance.objects.get(name="web"), 7 * GIB)
        more = self.vm("more", self.b, 4)
        self.client.post(reverse("instances:bulk_group"), {"action": "group_set", "vm_group": "Example AB", "vm": [more.pk]})
        more.refresh_from_db()
        self.assertEqual(more.vm_group, "")
        self.assertContains(self.client.get(pool.address(self.cluster)), "Example AB")
        shares = self.client.get(reverse("host_room", args=[self.a.pk])).json()["shares"]
        self.assertEqual(shares, [{"group": "Example AB", "memory": 2 * GIB, "cpus": None}])
        pool.rename_share(self.cluster, "Example AB", "Example")
        self.assertEqual(list(Cluster.objects.get(pk=self.cluster.pk).shares), ["Example"])
        self.client.post(url, {"group": "Example", "memory": "10", "cpus": "0", "delete": "1"})
        self.assertEqual(Cluster.objects.get(pk=self.cluster.pk).shares, {})

    def test_new_disks_are_refused(self):
        found = [{"name": "vm", "where": "nas:/vm", "capacity": 100 * 2**30, "used": 0, "promised": 140 * 2**30}]
        with patch("computes.pool._volumes", return_value=found):
            pool.refuse_disks(self.a, {"vm": 900 * 2**30})
            self.mode("tell", disk=150)
            pool.refuse_disks(self.a, {"vm": 10 * 2**30})
            with self.assertRaises(OperationError) as refused:
                pool.refuse_disks(self.a, {"vm": 11 * 2**30})
        self.assertEqual(refused.exception.values["left"], 10)

    def ask(self, **query):
        return self.client.get(reverse("resource_what_if", args=[self.cluster.pk]), {"try": "1", **query}).context

    def test_what_if(self):
        """15 GiB of each host are for VMs; web and db, 4 each, are redundant."""
        told = lambda found: [good for good, _text in found["told"]]  # noqa: E731
        found = self.ask(count="2", memory="4", cpus="2")
        self.assertEqual((told(found), found["before"]["memory"] // GIB, found["after"]["memory"] // GIB), ([True, True], 37, 29))
        found = self.ask(count="20", memory="4", cpus="2")
        self.assertIn("7 of 20 new VMs fit", found["told"][0][1])
        self.assertEqual(told(found), [False, False])  # and nothing is left for web and db elsewhere
        found = self.ask(count="20", memory="4", cpus="2", redundant="on")  # so fewer, when those are to be redundant too
        self.assertEqual(told(found), [False, True])
        found = self.ask(hosts="1", like=self.a.pk)
        self.assertEqual(found["after"]["memory"] // GIB, 52)
        found = self.ask(lost=self.a.pk)
        self.assertEqual((told(found), found["after"]["memory"] // GIB), ([True, True], 22))
        self.guests |= {self.b.pk: {"x": 14}, self.c.pk: {"y": 14}}
        self.assertFalse(told(self.ask(lost=self.a.pk))[0])
        self.assertEqual(self.ask(count="nonsense", memory="-3")["asked"], True)

    def test_when_it_is_full_and_which_vms(self):
        today = timezone.localdate()
        days = {(today - timedelta(days=ago)).isoformat(): [(100 - ago) * GIB, 200 * GIB, 8, 32] for ago in range(20)}
        self.cluster.pool_seen = {"days": days}
        found = pool.ahead(self.cluster)
        self.assertEqual((found["memory"]["left"], found["cpus"]["left"], found["cpus"]["known"]), (100, None, True))
        self.vm("off", self.a, 9)
        rows = lambda part: [vm.name for vm in self.client.get(reverse("resource_vms", args=[self.cluster.pk, part])).context["rows"]]  # noqa: E731
        self.assertEqual((rows("on"), rows("off"), rows("kept")), (["db", "web"], ["off"], ["off", "db", "web"]))
        self.assertEqual(self.client.get(reverse("resource_vms", args=[self.cluster.pk, "x"])).status_code, 404)

    def test_the_disks_of_a_pool(self):
        def volume(path, most, now, under=""):
            return MagicMock(**{"path.return_value": path, "info.return_value": [0, most, now], "XMLDesc.return_value": f"<volume><backingStore><path>{under}</path></backingStore></volume>" if under else "<volume/>"})
        nfs = MagicMock(**{"name.return_value": "vm", "info.return_value": [2, 100, 40, 60], "listAllVolumes.return_value": [
            volume("/vm/a.qcow2", 50, 10), volume("/vm/a.snap", 50, 5, "/vm/a.qcow2"), volume("/vm/b.raw", 30, 30), volume("/vm/x.iso", 900, 900)],
            "XMLDesc.return_value": "<pool type='netfs'><source><host name='nas'/><dir path='/export'/></source></pool>"})
        host = MagicMock(pk=self.a.pk)
        host.connection.listAllStoragePools.return_value = [nfs]
        with patch("vmbackups.models.BackupTargetPool.objects.filter") as backup, patch("storages.models.managed_pool", return_value=False):
            backup.return_value.values_list.return_value = []
            self.assertEqual(pool._volumes(host), [{"name": "vm", "where": "nas:/export", "capacity": 100, "used": 40, "promised": 80}])

    def test_a_definition(self):
        self.assertEqual(pool.size_of("<domain><memory unit='GiB'>2</memory><vcpu>3</vcpu></domain>"), (2 * GIB, 3))
        self.assertEqual(pool.size_of("<domain"), (0, 0))
        self.assertEqual(SavedConfig.objects.filter(xml=XML.format(4 * GIB, "web")).count(), 1)
