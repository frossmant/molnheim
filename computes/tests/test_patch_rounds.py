"""A maintenance round the panel does by itself: move away, install, restart, bring back."""
from datetime import timedelta
from unittest.mock import PropertyMock, patch

import libvirt
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from computes import patch_rounds
from computes.models import Cluster, Compute, MaintenanceRound
from computes.tests.test_bulk_migrate import DOMAIN, LOCAL
from instances.models import Instance
from operations.models import Alert, NotifyTarget, Operation
from operations.utils import words
from patches.models import PatchServer, PatchState


class RoundTests(TestCase):
    def setUp(self):
        self.root = User.objects.create_superuser("boss")
        self.client.force_login(self.root)
        self.cluster = Cluster.objects.create(customer="C", datacenter="S", name="lab")
        self.a, self.b = (Compute.objects.create(name=name, hostname=name, login="u", type=2, customer="C", datacenter="S", cluster="lab") for name in "ab")
        for n, host in enumerate((self.a, self.b)):
            PatchState.objects.create(system=n + 1, name=host.name, compute=host, security=2, read_at=timezone.now())
        PatchServer.objects.create(url="https://m.example.com", username="u", password="p", installs=True)
        NotifyTarget.objects.create(name="mail", kind="email", config={}, events=["cluster.patched"])
        self.vm = Instance.objects.create(compute=self.a, name="web", uuid="u1")
        self.status, self.active = True, 0
        for patcher in (patch.object(Compute, "status", new_callable=PropertyMock, side_effect=lambda *_: self.status),
                        patch("computes.views.read_hosts", side_effect=self.read), patch("computes.rounds.read_hosts", side_effect=self.read),
                        patch("computes.patch_rounds.leave", side_effect=self.leave),
                        patch("computes.jobs.Migrations.validate"), patch("operations.utils.concurrency", return_value=4)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.url = reverse("cluster_maintenance") + "?site=S&customer=C&cluster=lab"
        self.stuck = []

    def leave(self, compute, _user):
        return ([(self.vm.pk, self.b.pk)] if compute == self.a else []), self.stuck

    def read(self, hosts):
        for host in hosts:
            host.shown_capacity = {"active": self.active, "memory": 1, "cpus": 1}

    def start(self):
        self.client.post(self.url, {"action": "start", "automatic": "on", "which": "security"})
        return MaintenanceRound.objects.get()

    def go(self):
        patch_rounds.step_all()
        return MaintenanceRound.objects.get()

    def end(self, kind, state=Operation.SUCCEEDED):
        op = Operation.objects.get(kind=kind, state=Operation.QUEUED)
        Operation.objects.filter(pk=op.pk).update(state=state, finished_at=timezone.now())
        op.claims.all().delete()
        return op

    def test_it_goes_from_host_to_host(self):
        self.start()
        self.go()
        self.a.refresh_from_db()
        self.assertTrue(self.a.maintenance)
        self.go()  # its VMs still move
        self.assertEqual(Operation.objects.exclude(kind="panel.change").count(), 1)
        moved = self.end("host.bulk_migrate")
        Operation.objects.create(kind="instance.migrate", parent=moved, resource="x", resource_label="x", submission_key="m", state=Operation.SUCCEEDED,
                                 params={"instance": self.vm.pk, "target": self.b.pk})
        Instance.objects.update(compute=self.b)
        self.go()
        installing = Operation.objects.get(kind="patches.install")
        self.assertEqual((installing.params["which"], installing.params["restart"]), ("security", True))
        self.end("patches.install")
        self.go()
        self.status = "no route"  # it restarts
        self.assertEqual(self.go().stopped, [])
        self.status = True
        row = self.go()
        self.a.refresh_from_db()
        self.assertEqual((self.a.maintenance, row.done), (False, [self.a.pk]))
        self.go()
        self.b.refresh_from_db()
        self.assertFalse(self.b.maintenance)  # not before the VMs are back
        self.end("host.bring_back")
        PatchState.objects.filter(compute=self.b).update(security=0)
        self.go()  # nothing is missing on the other one
        row = self.go()
        self.assertEqual((row.automatic, row.done, row.stopped), (False, [self.a.pk, self.b.pk], []))
        self.assertIn("is patched", words(Alert.objects.get().subject))

    def test_what_goes_wrong_stops_it_and_an_administrator_goes_on(self):
        self.start()
        self.stuck = [("web", "A disk on local storage")]
        self.assertIn("web (A disk on local storage)", words(self.go().stopped))
        self.a.refresh_from_db()
        self.assertFalse(self.a.maintenance)
        self.go()
        self.assertEqual(Alert.objects.count(), 1)  # told once
        self.assertContains(self.client.get(self.url), "The round stopped:")
        self.stuck = []
        self.client.post(self.url, {"action": "go-on"})
        self.go()
        self.end("host.bulk_migrate")
        self.go()
        self.end("patches.install", Operation.FAILED)
        row = self.go()
        self.assertIn("were not installed", words(row.stopped))
        self.a.refresh_from_db()
        self.assertTrue(self.a.maintenance)  # left as it is
        self.client.post(self.url, {"action": "go-on"})
        self.go()
        self.assertEqual(Operation.objects.filter(kind="patches.install").count(), 2)

    def test_a_vm_left_on_the_host_or_a_host_that_stays_away_stops_it(self):
        self.start()
        Compute.objects.filter(pk=self.a.pk).update(maintenance_since=timezone.now())
        self.active = 1
        self.assertIn("VMs still run on a", words(self.go().stopped))
        self.client.post(self.url, {"action": "go-on"})
        self.status = "no route"
        self.assertEqual(self.go().stopped, [])
        with patch.object(patch_rounds, "RESTART", timedelta(0)):
            self.assertIn("has not answered", words(self.go().stopped))

    def test_it_is_refused_without_what_it_needs(self):
        PatchState.objects.filter(compute=self.b).delete()
        page = self.client.post(self.url, {"action": "start", "automatic": "on"}, follow=True)
        self.assertContains(page, "does not know these hosts: b")
        PatchServer.objects.update(installs=False)
        self.assertNotContains(self.client.get(self.url), "round-automatic")
        self.assertFalse(MaintenanceRound.objects.exists())
        self.client.post(self.url, {"action": "start"})  # by hand it goes without
        self.assertFalse(MaintenanceRound.objects.get().automatic)

    def test_by_hand_from_here(self):
        self.start()
        self.client.post(self.url, {"action": "by-hand"})
        self.go()
        self.assertFalse(Operation.objects.exclude(kind="panel.change").exists())


class LeaveTests(TestCase):
    def test_the_running_vms_go_where_they_can(self):
        conn = libvirt.open("test:///default")
        self.addCleanup(conn.close)
        host, other = (Compute.objects.create(cluster="lab", name=name, hostname=address, login="", password="", type=4)
                       for name, address in (("ev", "localhost"), ("ev-other", "198.51.100.31")))
        vms = {}
        for name, running, disk in (("pr-run", True, ""), ("pr-off", False, ""), ("pr-local", True, LOCAL)):
            domain = conn.defineXML(DOMAIN.format(name=name, disk=disk.format(name=name)))
            self.addCleanup(domain.undefine)
            if running:
                domain.create()
                self.addCleanup(domain.destroy)
            vms[name] = Instance.objects.create(compute=host, name=name, uuid=domain.UUIDString())
        with patch("vrtManager.connection.connection_manager.get_connection", return_value=conn), patch("instances.jobs.migration_target"), \
                patch("computes.reach.wvmInstances") as there:
            there.return_value.shares.side_effect = lambda _conn, directory: directory != "/local"
            moves, stuck = patch_rounds.leave(host, User.objects.create_superuser("boss"))
        self.assertEqual(moves, [(vms["pr-run"].pk, other.pk)])
        self.assertEqual([name for name, _why in stuck], ["pr-local"])
