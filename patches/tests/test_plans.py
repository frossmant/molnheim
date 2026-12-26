"""Installations at a chosen time, and the snapshots taken before them."""
from datetime import datetime, timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from appsettings.models import AppSettings
from computes.models import Compute
from instances.models import Instance
from operations.claims import Busy
from operations.models import Alert, NotifyTarget, Operation
from operations.utils import words
from patches import plans
from patches.models import BeforeSnapshot, PatchPlan, PatchServer, PatchState


class PlanTests(TestCase):
    def setUp(self):
        self.root = User.objects.create_superuser("boss")
        self.client.force_login(self.root)
        self.host = Compute.objects.create(name="srv1", hostname="192.0.2.1", login="u", type=2)
        self.web = Instance.objects.create(compute=self.host, name="web", uuid="u1")
        self.state = PatchState.objects.create(system=1, name="web", instance=self.web, security=1, read_at=timezone.now())
        self.of_host = PatchState.objects.create(system=2, name="srv1", compute=self.host, security=1, read_at=timezone.now())
        PatchServer.objects.create(url="https://m.example.com", username="u", password="p", installs=True, read_at=timezone.now())
        NotifyTarget.objects.create(name="mail", kind="email", config={}, events=["job.failed"])

    def post(self, **values):
        return self.client.post(reverse("patches:install"), {"state": [self.state.pk, self.of_host.pk], "which": "security", "submission_key": "k" * 32,
                                                             "due": f"{timezone.localtime() + timedelta(days=1):%Y-%m-%dT%H:%M}", **values}, follow=True)

    def test_it_is_planned_shown_and_cancelled(self):
        page = self.post(weekly="1", restart="1")
        plan = PatchPlan.objects.get()  # of the VM: a host's needs its VMs moved
        self.assertEqual((plan.state, plan.weekly, plan.restart, plan.snapshot), (self.state, True, True, False))
        self.assertContains(page, "srv1 is a host")
        self.assertContains(page, "every week")
        self.assertFalse(Operation.objects.exclude(kind="panel.change").exists())
        self.client.post(reverse("patches:forget_plan", args=[plan.pk]))
        self.assertFalse(PatchPlan.objects.exists())
        self.post(due="2020-01-01T10:00")
        self.assertFalse(PatchPlan.objects.exists())

    def plan(self, ago=timedelta(minutes=1), **values):
        return PatchPlan.objects.create(state=self.state, due=timezone.now() - ago, which="security", owner=self.root, **values)

    def test_it_is_queued_when_its_time_comes(self):
        self.plan(restart=True)
        PatchPlan.objects.create(state=self.state, due=timezone.now() + timedelta(hours=1), which="all", owner=self.root)
        plans.run()
        op = Operation.objects.get(kind="patches.install")
        self.assertEqual((op.params["which"], op.params["restart"], op.user), ("security", True, self.root))
        self.assertEqual(PatchPlan.objects.count(), 1)

    def test_it_goes_on_without_who_planned_it(self):
        self.plan()
        User.objects.filter(pk=self.root.pk).update(is_active=False)
        plans.run()
        op = Operation.objects.get(kind="patches.install")
        self.assertEqual((op.user.is_active, op.username), (True, "Molnheim"))

    def test_a_weekly_one_keeps_its_time_of_day(self):
        plan = self.plan(weekly=True)
        plans.run()
        due = PatchPlan.objects.get().due
        self.assertEqual(timezone.localtime(due).time(), timezone.localtime(plan.due).time())
        self.assertEqual((timezone.localtime(due).date() - timezone.localtime(plan.due).date()).days, 7)
        with timezone.override("Europe/Stockholm"):
            before = timezone.make_aware(datetime(2026, 10, 24, 2, 30))  # the clocks go back in the night after
            self.assertEqual(timezone.localtime(plans.next_week(before)).hour, 2)

    def test_a_busy_vm_is_tried_again_within_six_hours(self):
        self.plan()
        with patch.object(plans, "submit", side_effect=Busy("instance:u1")):
            plans.run()
            self.assertTrue(PatchPlan.objects.exists())
            PatchPlan.objects.update(due=timezone.now() - timedelta(hours=7))
            plans.run()
        self.assertFalse(PatchPlan.objects.exists())
        self.assertIn("web", words(Alert.objects.get().subject))

    def test_old_snapshots_go_and_needed_ones_stay(self):
        past = timezone.now() - timedelta(days=8)
        rows = {name: BeforeSnapshot.objects.create(instance=self.web, name=name, owner=self.root, installed_at=at)
                for name, at in (("gone", past), ("old", past), ("used", past), ("new", timezone.now()), ("failed", None))}
        Operation.objects.create(kind="snapshot.revert", resource="instance:u1", resource_label="x", submission_key="r", state=Operation.SUCCEEDED,
                                 params={"instance": self.web.pk, "name": "used"})
        with patch.object(Instance, "proxy") as proxy, patch.object(plans.jobs, "submit") as submit:
            proxy.instance.snapshotListNames.return_value = ["old", "used", "new", "failed"]
            plans.clean_up(timezone.now())
            self.assertEqual([call.args[2]["name"] for call in submit.call_args_list], ["old"])
            self.assertEqual(set(BeforeSnapshot.objects.values_list("name", flat=True)), {"old", "new", "failed"})
            AppSettings.objects.filter(key="PATCH_SNAPSHOT_DAYS").update(value="0")
            plans.clean_up(timezone.now())
            self.assertEqual(submit.call_count, 1)
        self.assertTrue(rows)
