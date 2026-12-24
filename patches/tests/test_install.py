"""Patches installed through SUSE Multi-Linux Manager or Uyuni."""
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from computes.models import Compute
from instances.models import Instance
from operations import claims, jobs, worker
from operations.jobs import get_kind
from operations.models import Operation, acquire
from operations.utils import words
from patches import install
from patches.models import PatchServer, PatchState
from vrtManager.util import OperationError

from .fake import FakeManager, erratum

HOLDER = "h1:1:a"


class InstallTests(TransactionTestCase):
    def setUp(self):
        self.fake = FakeManager()
        self.addCleanup(self.fake.close)
        self.fake.systems = {1: {"name": "web", "errata": [erratum("SUSE-1", reboot=True), erratum("FIX-1", "Bug Fix Advisory")]},
                             3: {"name": "srv1", "errata": [erratum("SUSE-1")]}}
        self.host = Compute.objects.create(name="srv1", hostname="192.0.2.1", login="u", type=2)
        self.web = Instance.objects.create(compute=self.host, name="web", uuid="11111111-0000-4000-8000-000000000001")
        PatchServer.objects.create(url=self.fake.url, username="api", password="secret", ca=self.fake.ca, installs=True)
        now = timezone.now()
        self.state = PatchState.objects.create(system=1, name="web", instance=self.web, security=1, other=1, read_at=now,
                                               patches=[{"name": "SUSE-1", "kind": "security", "reboot": True, "date": "", "synopsis": ""}])
        self.of_host = PatchState.objects.create(system=3, name="srv1", compute=self.host, security=1, read_at=now)
        self.root = User.objects.create_superuser("boss")
        self.client.force_login(self.root)
        self.looks = []
        for patcher in (patch.object(install, "LOOK_EVERY", 0), patch.object(install.time, "sleep", side_effect=self.look)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.then = []  # what happens there before each look

    def look(self, _seconds):
        (self.then.pop(0) if self.then else self.fake.finish)()

    def submit(self, **params):
        return jobs.submit("patches.install", self.root, {"state": self.state.pk, "which": "security", **params}, "key-patches-1")

    def run_job(self, op):
        """As the worker does, with its inspection of a job that raised."""
        acquire(HOLDER, "h1")
        Operation.objects.filter(pk=op.pk).update(state=Operation.RUNNING, worker=HOLDER, started_at=timezone.now())

        def inspect(pk, error):
            ended = get_kind(op.kind).reconcile(Operation.objects.get(pk=pk))
            jobs.finish(op, jobs.Outcome(ended.state, ended.result, ended.error if ended.state == Operation.SUCCEEDED else [*error, *ended.error]))
        worker.execute(SimpleNamespace(identity=HOLDER, recovery=SimpleNamespace(inspect_now=inspect)), op.pk)
        op.refresh_from_db()
        self.state.refresh_from_db()
        return op

    def test_the_security_patches_are_installed_and_read_again(self):
        op = self.run_job(self.submit())
        self.assertEqual(op.state, Operation.SUCCEEDED, op.error)
        action, = self.fake.actions.values()
        self.assertEqual((action["system"], action["errata"]), (1, [erratum("SUSE-1")["id"]]))
        self.assertEqual((op.result["changes"], self.state.security, self.state.other), (["SUSE-1"], 0, 1))
        self.assertTrue(PatchServer.current().asked)

    def test_it_restarts_only_when_a_patch_needs_it(self):
        self.run_job(self.submit(which="chosen", names=["FIX-1"], restart=True))
        self.assertEqual([action["errata"] is None for action in self.fake.actions.values()], [False])
        op = self.run_job(jobs.submit("patches.install", self.root, {"state": self.state.pk, "which": "all", "restart": True}, "key-patches-2"))
        self.assertEqual(op.state, Operation.SUCCEEDED, op.error)
        self.assertEqual([action["errata"] is None for action in self.fake.actions.values()], [False, False, True])

    def test_what_fails_there_is_told(self):
        self.then = [lambda: None, lambda: self.fake.finish("failed", "zypper: no space left")]
        op = self.run_job(self.submit())
        self.assertEqual(op.state, Operation.FAILED)
        self.assertIn("no space left", words(op.error))

    def test_a_user_who_may_only_read_there_installs_nothing(self):
        self.fake.read_only = True
        op = self.run_job(self.submit())
        self.assertEqual(op.state, Operation.FAILED)
        self.assertIn("may only read", words(op.error))
        self.assertEqual(self.fake.actions, {})

    def test_it_can_be_cancelled_until_the_system_begins(self):
        op = self.submit()

        def asked():
            Operation.objects.filter(pk=op.pk).update(cancel_requested=True)
        self.then = [asked]
        self.assertEqual(self.run_job(op).state, Operation.CANCELLED)
        self.assertEqual(self.fake.actions[100]["state"], "cancelled")
        self.fake.picked_up = True
        op = self.submit_again()
        self.then = [asked]
        self.assertEqual(self.run_job(op).state, Operation.SUCCEEDED)

    def submit_again(self):
        return jobs.submit("patches.install", self.root, {"state": self.state.pk, "which": "security"}, "key-patches-3")

    def test_a_system_that_never_begins_is_called_back(self):
        self.then = [lambda: None]
        with patch.object(install, "START_WITHIN", timezone.timedelta(0)):
            op = self.run_job(self.submit())
        self.assertEqual((op.state, self.fake.actions[100]["state"]), (Operation.FAILED, "cancelled"))
        self.assertIn("did not begin", words(op.error))

    def test_the_server_may_be_away_for_a_while(self):
        good = self.fake.url
        self.then = [lambda: PatchServer.objects.update(url="https://127.0.0.1:1"), lambda: PatchServer.objects.update(url=good)]
        self.assertEqual(self.run_job(self.submit()).state, Operation.SUCCEEDED)

    def test_after_a_restart_of_the_worker_it_is_followed_on(self):
        op = self.submit()
        Operation.objects.filter(pk=op.pk).update(intent={**op.intent, "patches": ["SUSE-1"], "reboot": True, "actions": [100]})
        self.fake.actions = {100: {"system": 1, "errata": [1], "state": "open", "message": ""}}
        op.refresh_from_db()
        kind = get_kind("patches.install")
        self.assertEqual(kind.reconcile(op).state, Operation.RUNNING)
        self.fake.finish()
        self.assertEqual(kind.reconcile(op).state, Operation.SUCCEEDED)
        op.intent.pop("actions")
        self.assertEqual(kind.reconcile(op).state, Operation.UNCERTAIN)

    def test_nothing_is_installed_without_leave(self):
        PatchServer.objects.update(installs=False)
        with self.assertRaises(OperationError):
            self.submit()
        self.assertNotContains(self.client.get(reverse("patches:index")), "install-form")
        PatchServer.objects.update(installs=True)
        self.assertContains(self.client.get(reverse("patches:index")), "install-form")
        self.assertContains(self.client.get(reverse("patches:detail", args=[self.state.pk])), 'value="SUSE-1"')
        self.client.force_login(User.objects.create_user("plain"))
        self.assertEqual(self.client.post(reverse("patches:install"), {"state": self.state.pk}).status_code, 403)

    def test_a_host_is_in_maintenance_first(self):
        with self.assertRaises(OperationError):
            self.submit(state=self.of_host.pk)
        Compute.objects.update(maintenance_since=timezone.now())
        op = self.run_job(self.submit(state=self.of_host.pk))
        self.assertEqual((op.state, op.resource), (Operation.SUCCEEDED, claims.compute_key(self.host.pk)))

    def test_the_page_queues_several_and_two_run_at_a_time(self):
        states = [self.state]
        for n in (5, 6):
            vm = Instance.objects.create(compute=self.host, name=f"vm{n}", uuid=f"11111111-0000-4000-8000-00000000000{n}")
            states.append(PatchState.objects.create(system=n, name=vm.name, instance=vm, security=1, read_at=timezone.now()))
        page = self.client.post(reverse("patches:install"), {"state": [s.pk for s in states], "which": "security", "submission_key": "a" * 32}, follow=True)
        self.assertContains(page, "3 installations are queued")
        self.assertEqual(sum("waits" in op.intent for op in Operation.objects.all()), 1)

    def test_a_snapshot_that_is_not_taken_stops_it(self):
        with patch("instances.jobs.require_idle", side_effect=lambda vm: vm), patch("instances.jobs._proxy"):
            self.client.post(reverse("patches:install"), {"state": self.state.pk, "which": "all", "snapshot": 1, "submission_key": "b" * 32})
        before, op = Operation.objects.get(kind="snapshot.create"), Operation.objects.get(kind="patches.install")
        self.assertEqual((op.params["snapshot"], before.params["external"]), (str(before.pk), True))
        self.assertIn(claims.instance_key(self.web.uuid), op.intent["waits"])
        jobs.finish(before, jobs.Outcome(Operation.FAILED))
        self.assertEqual(self.run_job(op).state, Operation.FAILED)
        self.assertEqual(self.fake.actions, {})
