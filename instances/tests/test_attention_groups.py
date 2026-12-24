"""Findings of one cause as one line of the Needs attention list (instances.attention.grouped)."""
from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from computes.models import Compute
from instances.models import Instance
from operations.models import Operation


class GroupTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser("boss"))
        self.host = Compute.objects.create(name="kvm1", hostname="192.0.2.1", login="u", type=2)
        self.old = timezone.now() - timedelta(days=60)

    def vms(self, count, **values):
        return [Instance.objects.create(compute=self.host, name=f"vm{n}", uuid=f"u{n}-{values}"[:36], **values) for n in range(count)]

    def entries(self):
        return self.client.get(reverse("attention")).context["entries"]

    def test_three_of_one_cause_are_a_group_and_two_are_not(self):
        self.vms(2, oldest_snapshot=self.old)
        self.assertEqual(["found" in entry for entry in self.entries()], [False, False])
        Instance.objects.create(compute=self.host, name="third", uuid="t", oldest_snapshot=self.old)
        group, = self.entries()
        self.assertEqual((group["kind"], group["names"], group["acknowledge"]), ("snapshots", "third, vm0, vm1", True))

    def test_another_cause_is_another_group(self):
        self.vms(3, disk_warning="Cache unsafe")
        self.vms(4, disk_warning="Raw image")
        self.assertEqual({group["title"]: len(group["found"]) for group in self.entries()}, {"Cache unsafe": 3, "Raw image": 4})
        self.assertNotContains(self.client.get(reverse("attention")), "Acknowledge all<")

    def test_only_what_is_sent_is_acknowledged(self):
        first, second, _third = self.vms(3, oldest_snapshot=self.old)
        page = self.client.get(reverse("attention"))
        self.assertContains(page, f'name="id" value="{first.pk}" form="acknowledge-')
        self.client.post(reverse("acknowledge_many", args=["snapshots"]), {"id": [first.pk, second.pk]})
        self.assertEqual([entry["item"]["row"].name for entry in self.entries()], ["vm2"])

    def test_failed_jobs_are_acknowledged_together(self):
        ops = [Operation.objects.create(kind="test.noop", resource=f"r{n}", resource_label="x", submission_key=str(n), state=Operation.FAILED) for n in range(3)]
        group, = self.entries()
        self.assertEqual(len(group["found"]), 3)
        self.client.post(reverse("acknowledge_many", args=["jobs"]), {"id": [str(op.pk) for op in ops]})
        self.assertEqual(self.entries(), [])
        self.assertEqual(self.client.post(reverse("acknowledge_many", args=["jobs"]), {"id": ["1"]}).status_code, 400)
        self.assertEqual(self.client.post(reverse("acknowledge_many", args=["disks"])).status_code, 404)
        self.client.force_login(User.objects.create_user("plain"))
        self.assertEqual(self.client.post(reverse("acknowledge_many", args=["jobs"])).status_code, 403)

    def test_several_findings_of_one_vm_are_under_its_name(self):
        from operations.claims import instance_key

        vm, other = self.vms(2, oldest_snapshot=self.old)
        Instance.objects.filter(pk=vm.pk).update(agent_issue="missing", disk_warning="Raw image")
        op = Operation.objects.create(kind="backup.create", resource=instance_key(vm.uuid), resource_label="x", submission_key="run", state=Operation.RUNNING,
                                      progress_done=1, progress_total=4)
        Operation.objects.create(kind="test.noop", resource=instance_key(vm.uuid), resource_label="kvm1/vm0", submission_key="bad", state=Operation.FAILED)
        first, second = self.entries()
        self.assertEqual((first["vm"], first["level"], first["job"], [item["kind"] for item in first["items"]]),
                         (vm, "warning", op, ["jobs", "agents", "disks", "snapshots"]))
        self.assertEqual(second["item"]["row"], other)
        page = self.client.get(reverse("attention"))
        self.assertContains(page, "data-working", count=1)
        self.assertContains(page, "data-item=", count=5)  # each is still a finding of its own, for the filters
        self.assertContains(page, reverse("acknowledge_snapshots", args=[other.pk]))
        self.assertNotContains(page, reverse("acknowledge_snapshots", args=[vm.pk]))  # while the job works
