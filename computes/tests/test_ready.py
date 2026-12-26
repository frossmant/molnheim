"""VMs that are asked for at the same moment, a share that is nearly full, and whether a cluster is ready to lose a host."""
import time
from contextlib import nullcontext
from datetime import timedelta
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

from computes import drills, pool, ready, spare
from computes.models import Cluster
from instances.models import Instance
from molnheim.common_tags import share_left
from operations.jobs import get_kind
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

    def test_disks_that_are_being_made(self):
        self.alone(pool={"mode": "tell", "disk": 100})
        op = self.job(self.b, 1)
        Operation.objects.filter(pk=op.pk).update(intent={**op.intent, "disks": {"vms": {"new": 60 << 30, "new-disk2": 10 << 30}}})
        shared, own = ({"name": "vms", "where": where, "capacity": 100 << 30, "used": 0, "promised": 20 << 30, "files": files} for where, files in (("nas:/vms", ["new-disk2.qcow2"]), ("kvm1", [])))
        with patch("computes.pool._volumes", side_effect=lambda *_args: [dict(shared)]):
            pool.refuse_disks(self.a, {"vms": 20 << 30})
            with self.assertRaises(OperationError):  # it is made on the other host, in the same storage
                pool.refuse_disks(self.a, {"vms": 21 << 30})
        with patch("computes.pool._volumes", side_effect=lambda *_args: [dict(own)]):
            pool.refuse_disks(self.a, {"vms": 80 << 30})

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

        with patch("computes.ready.ThreadPoolExecutor") as threads, patch("computes.ready.as_completed", side_effect=list), patch("computes.ready.close_old_connections"), patch("computes.bmc.look"), patch("computes.elsewhere.look") as looked, patch("computes.rescue.reached_by", side_effect=reached), \
                patch("computes.bmc.trouble", side_effect=lambda host: say("No answer") if host.pk == self.a.pk else []), patch("computes.ready._clock", side_effect=lambda host: {self.a.pk: 90, self.b.pk: 0}.get(host.pk)):
            threads.return_value = nullcontext(threads)
            threads.submit = lambda run, task: MagicMock(**{"result.return_value": run(task)})
            self.assertRedirects(self.client.post(url, {"submission_key": "key-ready-01"}), url, fetch_redirect_response=False)
            looked.assert_not_called()
            self.assertContains(self.client.get(url), "You can leave the page meanwhile")
            op = Operation.objects.get(kind="cluster.readiness")
            self.client.post(url, {"submission_key": "key-ready-02"})  # one at a time
            self.assertEqual(Operation.objects.count(), 1)
            notes = MagicMock()
            get_kind("cluster.readiness").run(op, notes)
            looked.assert_called_once()
        self.assertEqual(notes.note.call_args.kwargs, {"done": 15, "total": 16})
        self.assertEqual(self.client.get(url + "&progress=1").json(), {"running": True, "percent": 0})
        Operation.objects.update(state=Operation.SUCCEEDED)
        self.assertEqual(self.client.get(url + "&progress=1").json()["running"], False)
        rows = Cluster.objects.get(pk=self.cluster.pk).readiness["rows"]
        found = {(part, who): (state, words(text)) for part, state, who, text, *_more in rows}
        self.assertEqual({key: found[key][0] for key in found if key[0] in ("hosts", "bmc", "clock", "reach")}, {
            ("hosts", "kvm1"): "good", ("hosts", "kvm2"): "good", ("hosts", "kvm3"): "bad", ("bmc", "kvm1"): "bad", ("bmc", "kvm2"): "good", ("bmc", "kvm3"): "good",
            ("clock", "kvm1"): "bad", ("clock", "kvm2"): "good", ("clock", "kvm3"): "look", ("reach", "kvm1"): "good", ("reach", "kvm2"): "bad", ("reach", "kvm3"): "good"})
        self.assertIn("90 seconds", found["clock", "kvm1"][1])
        self.assertEqual((found["power", "kvm1, kvm2, kvm3"][0], found["told", ""][0], found["elsewhere", "web"][0]), ("look", "look", "look"))
        self.assertEqual({key: found[key][0] for key in found if key[0] == "tried"}, {("tried", "kvm1"): "look"})  # only it has redundant VMs
        page = self.client.get(url)
        self.assertContains(page, "things to fix first")
        self.assertContains(page, "Check again")
        self.assertContains(page, "chronyc makestep")
        self.assertContains(page, "docker compose exec -u www-data molnheim ssh -o BatchMode=yes root@kvm3 date")

    def test_the_check_of_the_week(self):
        def rows(*wrong):
            return {"at": 1, "rows": [["bmc", "good", "kvm3", say("The BMC answers"), ""], *(["bmc", "bad", name, say("No answer"), ""] for name in wrong), ["backup", "bad", "web, db", say("Without a new enough backup or a schedule."), ""]]}

        with patch("computes.ready.alert") as alert:
            for before, now, told in ((None, rows("kvm1"), 0), (rows("kvm1"), rows("kvm1"), 0), (rows("kvm1", "kvm2"), rows("kvm1"), 0), (rows("kvm1"), rows("kvm1", "kvm2"), 1)):
                self.cluster.readiness = before or {}
                with patch("computes.ready.check", return_value=now):
                    ready.again(self.cluster)
                self.assertEqual(alert.call_count, told)
        self.assertEqual(words(alert.call_args.args[1]), "kvm2: No answer")
        ready._next = 0
        with patch("computes.ready.threading.Thread") as thread:
            ready.run()
            thread.return_value.start.assert_called_once_with()
            thread.return_value.is_alive.return_value = False
            ready._next = 0
            Cluster.objects.update(readiness={"at": time.time(), "rows": []})
            ready.run()
            thread.return_value.start.assert_called_once_with()
        ready._running, ready._next = None, 0

    def test_failovers_that_were_tried(self):
        self.assertEqual(drills.stands(self.a)[0], "look")
        drills.keep(self.a, True, "web", "kvm2", 21, [])
        self.a.refresh_from_db()
        state, told = drills.stands(self.a)
        self.assertEqual(state, "good")
        self.assertIn("web ran on kvm2 after 21 seconds", words(told))
        for _again in range(12):
            drills.keep(self.a, False, "db", "kvm3", None, say("No disk"))
        self.a.refresh_from_db()
        self.assertEqual((drills.stands(self.a)[0], len(self.a.drills)), ("bad", 10))
        page = render_to_string("computes/failure.html", {"compute": self.a, "alive": True, "all": 0, "drills": drills.shown(self.a)})
        self.assertIn("No disk", page)
        self.a.drills = [{**self.a.drills[0], "good": True, "at": time.time() - 200 * 86400}]
        self.assertEqual(drills.stands(self.a)[0], "look")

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
        for part, text in (("memory", "The VM group Example AB has 6\xa0GiB of memory left."), ("cpus", "")):  # and where a VM is given more
            self.assertEqual(" ".join(strip_tags(render_to_string("share_left.html", share_left(Instance.objects.get(name="web"), part))).split()), text.replace("\xa0", " "))
