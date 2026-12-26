"""VMs that are asked for at the same moment, a share that is nearly full, and whether a cluster is ready to lose a host."""
from contextlib import nullcontext
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from computes import pool, ready, spare
from computes.models import Cluster
from instances.models import Instance
from operations.models import Operation
from operations.utils import say, words
from vrtManager.util import OperationError

from .test_rescue import GIB, Fixture


class ComingTests(Fixture):
    def job(self, host, memory, minutes=0, state=Operation.QUEUED, **params):
        op = Operation.objects.create(kind="instance.create", resource="x", resource_label="x", user=self.boss, username="rescuer", submission_key=uuid4().hex, state=state,
                                      finished_at=timezone.now() if state == Operation.SUCCEEDED else None, params=params, intent={"compute": host.pk, "uuid": str(uuid4()), "name": "new", "takes": [memory * GIB, 2]})
        Operation.objects.filter(pk=op.pk).update(created_at=timezone.now() + timedelta(minutes=minutes))
        op.refresh_from_db()
        return op

    def alone(self, **changes):
        Cluster.objects.filter(pk=self.cluster.pk).update(redundancy=[], failover={}, **changes)

    def test_one_that_is_being_made_has_its_room(self):
        self.alone(pool={"mode": "all"})
        spare.refuse_new(self.a, 7 * 1024)  # 1 GiB is left to the host
        first, second = self.job(self.a, 5), self.job(self.a, 5, minutes=1)
        with self.assertRaises(OperationError):
            spare.refuse_new(self.a, 1024)
        with pool.of_job(first):  # the first of them is made, the second is not
            spare.refuse_new(self.a, 5 * 1024)
        with pool.of_job(second), self.assertRaises(OperationError):
            spare.refuse_new(self.a, 5 * 1024)
        Operation.objects.filter(pk=first.pk).update(state=Operation.FAILED)
        with pool.of_job(second):
            spare.refuse_new(self.a, 5 * 1024)

    def test_it_counts_once(self):
        self.alone(pool={"mode": "all"})
        op = self.job(self.a, 4, state=Operation.SUCCEEDED)
        self.assertEqual(pool.coming(), [])  # it is gone again
        vm = Instance.objects.create(name="new", uuid=op.intent["uuid"], compute=self.a)
        self.assertEqual([row["size"][0] for row in pool.coming()], [4 * GIB])
        vm.saved_configs.create(digest="x", xml="<domain/>")
        self.assertEqual(pool.coming(), [])

    def test_a_share_and_a_redundancy_group(self):
        self.alone(shares={"Example AB": {"memory": 10, "cpus": 0}})
        self.job(self.b, 6, vm_group="Example AB / Data")
        spare.refuse_new(self.b, 4 * 1024, group="Example AB")
        with self.assertRaises(OperationError):
            spare.refuse_new(self.b, 5 * 1024, group="Example AB")
        self.assertEqual(pool.nearly(), [])
        self.job(self.b, 3, vm_group="Example AB")
        (row,) = pool.nearly()
        self.assertEqual((row["group"], row["percent"]), ("Example AB", 90))
        self.assertContains(self.client.get(reverse("attention")), "It has 90% of its share of lab")

    def test_the_room_kept_for_a_lost_host(self):
        spare.refuse_new(self.b, 8 * 1024, True)
        self.job(self.b, 8)
        self.job(self.c, 8)
        with self.assertRaises(OperationError):
            spare.refuse_new(self.b, 7 * 1024, True)


class ReadyTests(Fixture):
    def test_what_is_to_fix(self):
        scope = "?customer=&site=Default&cluster=lab"
        url = reverse("readiness") + scope
        self.assertContains(self.client.get(url), "Check now")
        self.down.add(self.c.pk)

        def reached(peer, host):
            return None if peer.pk == self.c.pk else host.pk != self.b.pk

        with patch("computes.ready.ThreadPoolExecutor") as threads, patch("computes.ready.close_old_connections"), patch("computes.bmc.look"), patch("computes.rescue.reached_by", side_effect=reached), \
                patch("computes.bmc.trouble", side_effect=lambda host: say("No answer") if host.pk == self.a.pk else []), patch("computes.ready._clock", side_effect=lambda host: {self.a.pk: 90, self.b.pk: 0}.get(host.pk)):
            threads.return_value = nullcontext(threads)
            threads.map = map
            self.assertRedirects(self.client.post(url), url, fetch_redirect_response=False)
        rows = Cluster.objects.get(pk=self.cluster.pk).readiness["rows"]
        found = {(part, who): (state, words(text)) for part, state, who, text, _url in rows}
        self.assertEqual({key: found[key][0] for key in found if key[0] in ("hosts", "bmc", "clock", "reach")}, {
            ("hosts", "kvm1"): "good", ("hosts", "kvm2"): "good", ("hosts", "kvm3"): "bad", ("bmc", "kvm1"): "bad", ("bmc", "kvm2"): "good", ("bmc", "kvm3"): "good",
            ("clock", "kvm1"): "bad", ("clock", "kvm2"): "good", ("clock", "kvm3"): "look", ("reach", "kvm1"): "good", ("reach", "kvm2"): "bad", ("reach", "kvm3"): "good"})
        self.assertIn("90 seconds", found["clock", "kvm1"][1])
        self.assertEqual((found["power", "kvm1, kvm2, kvm3"][0], found["told", ""][0], found["elsewhere", "web"][0]), ("look", "look", "look"))
        page = self.client.get(url)
        self.assertContains(page, "things to fix first")
        self.assertContains(page, "Check again")

    def test_the_clock_of_a_host(self):
        for there, off in ((1000, 0), (1001, 0), (1060, 59), (900, -99)):
            with patch("computes.ready.time.time", side_effect=[1000.0, 1001.0]), patch("computes.ready.subprocess.run") as run:
                run.return_value.stdout = f"{there}\n".encode()
                self.assertEqual(ready._clock(self.a), off)

    def test_the_page_of_a_user_says_what_the_group_has_left(self):
        Cluster.objects.filter(pk=self.cluster.pk).update(shares={"Example AB": {"memory": 10, "cpus": 0}}, vm_groups=["Example AB"])
        Instance.objects.filter(name="web").update(vm_group="Example AB")
        user = get_user_model().objects.create_user("plain")
        self.client.force_login(user)
        with patch("instances.own_vm.create_places", return_value=[(self.a, "Example AB / Data")]), patch("instances.own_vm._connect") as conn, \
                patch("instances.own_vm.vm_pools", return_value=["vms"]), patch("instances.own_vm.media", return_value=[]):
            conn.return_value.get_networks.return_value = ["lan"]
            self.assertContains(self.client.get(reverse("instances:new_vm")), "The VM group Example AB has 6\xa0GiB of memory left")
