from unittest import mock

import libvirt
from django.test import TestCase

from computes.models import Compute
from instances import jobs
from instances.models import Instance
from operations.models import Alert, NotifyTarget, Operation
from operations.utils import words

PAUSED_IOERROR = (libvirt.VIR_DOMAIN_PAUSED, libvirt.VIR_DOMAIN_PAUSED_IOERROR)
RUNNING = (libvirt.VIR_DOMAIN_RUNNING, libvirt.VIR_DOMAIN_RUNNING_BOOTED)
PAUSED_BY_USER = (libvirt.VIR_DOMAIN_PAUSED, libvirt.VIR_DOMAIN_PAUSED_USER)


class FaultAlertTests(TestCase):
    def setUp(self):
        self.target = NotifyTarget.objects.create(name="t", kind="webhook", config={"url": "http://192.0.2.9/hook"}, events=["vm.fault"], repeat=0,
                                                  recoveries=False)
        self.compute = Compute.objects.create(name="h1", hostname="192.0.2.71", login="u", password="p", type=1)
        self.vm = Instance.objects.create(compute=self.compute, name="vm1", uuid="71717171-0000-4000-8000-000000000001")

    def watch(self, state):
        """One pass with the host's VM in state (state, reason), or the host not answering (None)."""
        answer = None if state is None else {self.vm.uuid: ["vm1", *state]}
        with mock.patch.object(jobs.utils, "host_domain_states", return_value={self.compute.pk: answer}):
            jobs.watch_faults()
        self.vm.refresh_from_db()

    def test_a_fault_is_alerted_once_and_again_after_the_vm_recovers(self):
        self.watch(PAUSED_IOERROR)
        self.assertEqual([(words(a.subject), words(a.text)) for a in Alert.objects.all()],
                         [("VM fault: vm1", "vm1 on h1: Paused by a disk error")])
        self.watch(PAUSED_IOERROR)
        self.watch(None)  # a host that does not answer changes nothing
        self.assertEqual(Alert.objects.count(), 1)
        self.watch(RUNNING)
        self.assertEqual(self.vm.fault, "")
        self.watch(PAUSED_IOERROR)
        self.assertEqual(Alert.objects.count(), 2)

    def test_no_alert_for_an_ordinary_state_nor_without_a_channel(self):
        self.watch(PAUSED_BY_USER)
        self.assertFalse(Alert.objects.exists())
        NotifyTarget.objects.update(enabled=False)
        with mock.patch.object(jobs.utils, "host_domain_states") as read:
            jobs.watch_faults()
        read.assert_not_called()  # no host is read for nobody

    def test_a_fault_is_told_again_after_the_channels_were_off(self):
        self.watch(PAUSED_IOERROR)
        NotifyTarget.objects.update(enabled=False)
        self.watch(PAUSED_IOERROR)
        self.assertEqual(self.vm.fault, "")  # nobody heard of what happens meanwhile
        NotifyTarget.objects.update(enabled=True)
        self.watch(PAUSED_IOERROR)
        self.assertEqual(Alert.objects.count(), 2)

    def test_the_end_of_a_fault_is_told_to_who_wants_it(self):
        NotifyTarget.objects.update(recoveries=True)
        self.watch(PAUSED_IOERROR)
        self.watch(RUNNING)
        self.assertEqual([(a.resolved, words(a.text)) for a in Alert.objects.order_by("pk")],
                         [(False, "vm1 on h1: Paused by a disk error"), (True, "vm1 runs again on h1.")])

    def test_a_vm_started_or_stopped_outside_the_panel_is_told(self):
        NotifyTarget.objects.update(events=["vm.started", "vm.stopped"])
        off = (libvirt.VIR_DOMAIN_SHUTOFF, libvirt.VIR_DOMAIN_SHUTOFF_SHUTDOWN)
        self.watch(RUNNING)  # as it is: nothing has changed yet
        self.watch(off)
        self.assertEqual([a.event for a in Alert.objects.all()], ["vm.stopped"])
        # one a job of the panel started is told of by the job
        job = Operation.objects.create(kind="instance.start", resource=f"instance:{self.vm.uuid}", submission_key="k", state=Operation.RUNNING)
        self.watch(RUNNING)
        self.assertEqual(Alert.objects.count(), 1)
        job.delete()
        NotifyTarget.objects.update(enabled=False)
        self.watch(RUNNING)
        self.assertIsNone(self.vm.seen_on)

    def test_a_new_finding_and_the_end_of_a_shortage_are_told(self):
        import time

        NotifyTarget.objects.update(events=["vm.usage", "vm.finding"], recoveries=True)
        now = int(time.time())
        self.vm.tuning_samples = [[now - 900 + 300 * i, 290_000_000_000 * i, 1, 50] for i in range(4)]
        self.vm.note_findings("<domain><on_crash>restart</on_crash><devices><channel><target name='org.qemu.guest_agent.0'/></channel></devices></domain>")
        self.vm.note_findings("<domain><on_crash>restart</on_crash><devices><channel><target name='org.qemu.guest_agent.0'/></channel></devices></domain>")
        self.assertEqual(sorted((a.event, a.level, words(a.subject)) for a in Alert.objects.all()),
                         [("vm.finding", "info", "vm1: Automatic restart after a crash"), ("vm.usage", "warning", "vm1: Short of CPU")])
        self.vm.tuning_samples = []
        self.vm.note_findings("<domain><on_crash>destroy</on_crash><devices/></domain>")
        self.assertEqual([words(a.subject) for a in Alert.objects.filter(resolved=True)], ["vm1: Short of CPU"])
