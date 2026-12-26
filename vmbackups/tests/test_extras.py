import json
from datetime import time, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import libvirt
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from computes.models import Compute
from instances.models import Instance
from operations import jobs
from operations.jobs import Cancelled, Context
from operations.models import Claim, Operation, acquire
from vmbackups import extras, schedule
from vmbackups.forms import PolicyForm
from vmbackups.jobs import CopyBackup, TestBackup, beyond_keep
from vmbackups.models import Backup, BackupFile, BackupPolicy, BackupTarget, BackupTargetPool, RestoreTest
from vmbackups.tests import test_restore
from vrtManager.util import OperationError

TestBackup.__test__ = False
WORKER = test_restore.WORKER


class JobBase(test_restore.RestoreTests):
    def job(self, kind, **raw):
        op = jobs.submit(kind, self.admin, {"backup": str(self.backup.uuid), **raw}, f"key-{Operation.objects.count():09}")
        acquire(WORKER, "molnheim-test")
        Operation.objects.filter(pk=op.pk).update(state=Operation.RUNNING, worker=WORKER)
        op.refresh_from_db()
        return op

    def ctx(self, op):
        return Context(op, SimpleNamespace(identity=WORKER))


# the inherited restore tests run in their own module
for _name in dir(test_restore.RestoreTests):
    if _name.startswith("test_"):
        setattr(JobBase, _name, None)


class RestoreTestJobTests(JobBase):
    def setUp(self):
        super().setUp()
        self.guest = MagicMock()
        self.guest.get_status.return_value = libvirt.VIR_DOMAIN_RUNNING
        self.guest.is_agent_ready.return_value = True
        self.dom = MagicMock()
        self.there = True
        self.dom.undefineFlags.side_effect = lambda flags: setattr(self, "there", False)

        def lookup(uuid):
            if not self.there:
                raise test_restore.error(libvirt.VIR_ERR_NO_DOMAIN)
            return self.dom
        self.conn.wvm.lookupByUUIDString.side_effect = lookup
        for name, value in (("vmbackups.jobs.wvmInstance", MagicMock(return_value=self.guest, _refuse_taken=MagicMock())),
                            ("vmbackups.jobs.time", MagicMock(monotonic=MagicMock(side_effect=range(0, 10**6, 100))))):
            patcher = patch(name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_op(self, **raw):
        Claim.objects.all().delete()
        self.there = True
        self.dom.reset_mock()
        self.removed.clear()
        return self.job("backup.test", compute=self.compute.pk, pool="default", name="restore-test-1", **raw)

    test_op.__test__ = False

    def removed_all(self, op):
        self.dom.destroy.assert_called()
        self.assertFalse(self.there)
        self.assertIn("restore-test-1-vda.qcow2", self.removed)
        self.assertIn("restore-test-1_VARS.fd", self.removed)
        self.assertFalse(Instance.objects.filter(uuid=op.intent["uuid"]).exists())

    def test_a_guest_whose_agent_answers_passes_and_its_copy_is_removed(self):
        op = self.test_op(agent=True)
        result = TestBackup().run(op, self.ctx(op))
        self.assertIn("agent answered", str(result["note"]))
        self.assertEqual(self.defined().xpath("devices/interface/link/@state"), ["down"])
        self.removed_all(op)

    def test_a_guest_that_never_answers_fails_only_when_its_vm_has_an_agent(self):
        self.guest.is_agent_ready.return_value = False
        op = self.test_op(agent=True)
        with self.assertRaises(OperationError):
            TestBackup().run(op, self.ctx(op))
        self.removed_all(op)
        outcome = TestBackup().reconcile(op)
        self.assertEqual(outcome.state, Operation.FAILED)
        self.assertIn("did not answer", str(outcome.error))
        op = self.test_op()
        self.assertIn("without a guest agent", str(TestBackup().run(op, self.ctx(op))["note"]))

    def test_a_guest_that_stops_fails_and_a_cancel_removes_the_copy(self):
        self.guest.get_status.return_value = libvirt.VIR_DOMAIN_SHUTOFF
        op = self.test_op()
        with self.assertRaises(OperationError):
            TestBackup().run(op, self.ctx(op))
        op = self.test_op()
        Operation.objects.filter(pk=op.pk).update(cancel_requested=True)
        with self.assertRaises(Cancelled):
            TestBackup().run(op, self.ctx(op))
        self.removed_all(op)
        self.assertEqual(TestBackup().reconcile(op).state, Operation.CANCELLED)

    def test_a_worker_that_stopped_midway_leaves_nothing(self):
        op = self.test_op()
        op.intent = {**op.intent, "copied": ["vda"], "nvram": "/x/restore-test-1_VARS.fd"}
        self.conn.file_pools.return_value = {"default": (self.dest, "/dest")}
        outcome = TestBackup().reconcile(op)
        self.assertEqual(outcome.state, Operation.FAILED)
        self.removed_all(op)


class CopyTests(JobBase):
    def setUp(self):
        super().setUp()
        self.second = BackupTarget.objects.create(name="offsite")
        BackupTargetPool.objects.create(target=self.second, compute=self.compute, pool="b2", pool_uuid="v")
        self.put = {}
        self.tpool.info.return_value = [2, 100 * test_restore.GIB, 0, 100 * test_restore.GIB]
        patcher = patch("vmbackups.jobs.put_file", side_effect=lambda conn, pool, name, data, owner, **kw: self.put.update({name: data}) or "sum")
        patcher.start()
        self.addCleanup(patcher.stop)
        Backup.objects.update(manifest={"format": 1, "parent": "x", "checkpoint": "c", "consistency": "frozen"}, consistency="frozen",
                              created_at=timezone.now() - timedelta(days=2))
        BackupFile.objects.filter(role="disk").update(size=5)
        self.backup.refresh_from_db()

    def test_a_copy_is_a_full_backup_of_the_same_moment(self):
        Backup.objects.update(manifest={"format": 1, "parent": None, "checkpoint": "c"})
        op = self.job("backup.copy", target=self.second.pk)
        result = CopyBackup().run(op, self.ctx(op))
        copy = Backup.objects.get(uuid=result["backup"])
        self.assertEqual((copy.state, copy.target, copy.copy_of, copy.created_at, copy.parent, copy.checkpoint),
                         (Backup.READY, self.second, self.backup, self.backup.created_at, None, ""))
        self.assertEqual({f.role for f in copy.files.all()}, {"disk", "domain", "nvram"})
        manifest = json.loads(self.put[f"{copy.prefix}-manifest.json"])
        self.assertEqual((manifest["backup"], manifest["parent"]), (str(copy.uuid), None))
        self.assertTrue(all(copy.owns(f["volume"]) for f in manifest["files"]))
        self.assertEqual(CopyBackup().reconcile(op).state, Operation.SUCCEEDED)

    def test_a_failed_copy_leaves_no_file(self):
        Backup.objects.update(manifest={"format": 1})
        op = self.job("backup.copy", target=self.second.pk)
        self.storage.clone_volume.side_effect = libvirt.libvirtError("full")
        with self.assertRaises(libvirt.libvirtError):
            CopyBackup().run(op, self.ctx(op))
        self.assertEqual(CopyBackup().reconcile(op).state, Operation.FAILED)
        copy = Backup.objects.get(copy_of=self.backup)
        self.assertEqual(copy.state, Backup.FAILED)
        self.assertIn(f"{copy.prefix}-vda.qcow2", self.removed)

    def test_a_target_no_host_shares_is_refused(self):
        BackupTargetPool.objects.filter(target=self.second).delete()
        Backup.objects.update(manifest={"format": 1})
        with self.assertRaisesMessage(OperationError, "No host has a storage pool of both"):
            self.job("backup.copy", target=self.second.pk)


class ScheduleTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("x-admin", "a@example.com", "pw")
        self.client.force_login(self.admin)
        self.host = Compute.objects.create(name="h", hostname="192.0.2.9", login="u", type=2)
        self.first, self.second = (BackupTarget.objects.create(name=name) for name in ("near", "far"))
        for target in (self.first, self.second):
            BackupTargetPool.objects.create(target=target, compute=self.host, pool=target.name, pool_uuid="u")
        self.vms = [Instance.objects.create(compute=self.host, name=f"v{i}", uuid=f"v{i}") for i in range(2)]
        self.policy = BackupPolicy.objects.create(name="p", target=self.first, time=time(0, 0), keep=2, owner=self.admin, compute=self.host,
                                                  copy_target=self.second, copy_keep=1, test_weekly=2)
        self.now = timezone.now()
        self.backups = [self.backup(vm, i) for vm in self.vms for i in (2, 1)]

    def backup(self, vm, days, **fields):
        row = Backup.objects.create(**{"target": self.first, "policy": self.policy, **fields}, instance=vm, vm_uuid=vm.uuid, vm_name=vm.name,
                                    compute_name="h", state=Backup.READY)
        Backup.objects.filter(pk=row.pk).update(created_at=self.now - timedelta(days=days))
        row.refresh_from_db()
        return row

    def test_each_newest_backup_is_copied_once_and_the_older_copies_deleted(self):
        with patch.object(jobs, "submit") as submit:
            extras.copy()
        self.assertEqual({call.args[2]["backup"] for call in submit.call_args_list}, {str(self.backups[1].uuid), str(self.backups[3].uuid)})
        old = self.backup(self.vms[0], 2, target=self.second, policy=None, copy_policy=self.policy, copy_of=self.backups[0])
        self.backup(self.vms[0], 1, target=self.second, policy=None, copy_policy=self.policy, copy_of=self.backups[1])
        self.backup(self.vms[1], 1, target=self.second, policy=None, copy_policy=self.policy, copy_of=self.backups[3])
        self.assertEqual(beyond_keep(self.policy, self.vms[0].pk), [])
        with patch.object(jobs, "submit") as submit:
            extras.copy()
        self.assertEqual([(call.args[0], call.args[2]["backup"]) for call in submit.call_args_list], [("backup.delete", str(old.uuid))])
        from vmbackups.jobs import _beyond_keep
        self.assertTrue(_beyond_keep(old, self.policy.pk))

    def test_the_vm_tested_longest_ago_is_next_and_only_so_many_a_week(self):
        with patch.object(extras, "_place", return_value=(self.host, "default")), patch.object(extras, "_has_agent", return_value=True), \
                patch.object(jobs, "submit", return_value=None) as submit:
            first = extras.start_test(self.policy)
            self.assertEqual(submit.call_args.args[0], "backup.test")
            RestoreTest.objects.update(state=RestoreTest.PASSED)
            second = extras.start_test(self.policy)
        self.assertEqual({first.instance, second.instance}, set(self.vms))
        self.assertEqual(second.backup.created_at, self.now - timedelta(days=1))
        RestoreTest.objects.all().delete()
        noon = timezone.localtime(self.now).replace(hour=12)
        self.assertEqual(list(extras.due_tests(noon)), [self.policy])
        row = RestoreTest.objects.create(policy=self.policy, instance=self.vms[0], taken_at=self.now, state=RestoreTest.PASSED)
        self.assertEqual(list(extras.due_tests(timezone.now())), [])  # one a day
        RestoreTest.objects.update(state=RestoreTest.SUBMITTED, operation=None)
        extras.settle()
        row.refresh_from_db()
        self.assertEqual(row.state, RestoreTest.SKIPPED)

    def test_no_room_is_told(self):
        with patch.object(extras, "_place", return_value=None):
            row = extras.start_test(self.policy)
        self.assertEqual(row.state, RestoreTest.SKIPPED)
        page = self.client.get(reverse("vmbackups:policy", args=[self.policy.pk]))
        self.assertContains(page, "No host of the backup target")

    def test_a_copy_under_test_is_not_backed_up(self):
        op = Operation.objects.create(kind="backup.test", user=self.admin, username="a", submission_key="k" * 9, resource="r", resource_label="r",
                                      params={}, state=Operation.RUNNING, intent={"uuid": "v1"})
        self.assertEqual(list(self.policy.vms()), [self.vms[0]])
        Operation.objects.filter(pk=op.pk).update(state=Operation.SUCCEEDED)
        self.assertEqual(list(self.policy.vms()), self.vms)

    def test_the_form(self):
        data = {"name": "q", "target": self.first.pk, "scope": "compute", "compute": self.host.pk, "time": "02:00", "keep": 1, "keep_weekly": 0,
                "keep_monthly": 0, "full_every": 1, "weekdays": list("0123456")}
        form = PolicyForm(data)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual((form.save(commit=False).copy_keep, form.instance.test_weekly), (7, 0))
        self.assertIn("copy_target", PolicyForm({**data, "copy_target": self.first.pk}).errors)
        BackupTargetPool.objects.filter(target=self.second).delete()
        self.assertIn("copy_target", PolicyForm({**data, "copy_target": self.second.pk}).errors)
        self.assertIn("test_weekly", PolicyForm({**data, "test_weekly": 8}).errors)

    def test_retention_leaves_a_backup_being_copied(self):
        self.backup(self.vms[0], 0)
        copying = self.backup(self.vms[0], 2, target=self.second, policy=None, copy_of=self.backups[0])
        Backup.objects.filter(pk=copying.pk).update(state=Backup.CREATING)
        with patch.object(jobs, "submit") as submit:
            schedule.retain()
            self.assertFalse(submit.called)
            Backup.objects.filter(pk=copying.pk).update(state=Backup.READY)
            schedule.retain()
        self.assertEqual(submit.call_args.args[2]["backup"], str(self.backups[0].uuid))
