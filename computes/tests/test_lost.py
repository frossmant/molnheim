"""A host that fails: which VMs fit elsewhere, and starting them there without ever running one twice."""
import os
import tempfile
from datetime import timedelta
from unittest.mock import MagicMock, patch

import libvirt
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from computes import lost
from computes.jobs import StartElsewhere
from computes.models import Compute
from instances.models import HostSample, Instance, LostStart, SavedConfig
from operations.models import Operation
from power.models import HostPower
from vrtManager.util import OperationError

XML = """<domain type='kvm'><name>app</name><uuid>{uuid}</uuid><memory unit='KiB'>4194304</memory><os><type arch='x86_64' machine='pc'>hvm</type></os>
<devices><emulator>/usr/bin/qemu-kvm</emulator><disk type='file' device='disk'><source file='{disk}'/><target dev='vda'/></disk>
<disk type='file' device='cdrom'><source file='/nowhere/x.iso'/><target dev='sda'/></disk>
<interface type='bridge'><source bridge='lo'/></interface><graphics type='vnc' listen='0.0.0.0'/>{more}</devices></domain>"""


def missing():
    err = libvirt.libvirtError("no domain")
    err.err = (libvirt.VIR_ERR_NO_DOMAIN, 0, "no domain", 0, "", None, None, -1, -1)
    return err


class LostTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("lost_admin", "a@example.com", "x")
        self.client.force_login(self.admin)
        self.a, self.b = (Compute.objects.create(cluster="lab", name=name, hostname=f"192.0.2.{n}", type=2, login="root") for n, name in ((1, "kvm01"), (2, "kvm02")))
        self.vm = Instance.objects.create(name="app", compute=self.a, uuid="00000000-0000-4000-8000-000000000001")
        self.disk = tempfile.NamedTemporaryFile(suffix=".img")
        self.addCleanup(self.disk.close)
        self.away(5)
        os.utime(self.disk.name, (timezone.now().timestamp() - 400,) * 2)
        self.save()
        self.conn = MagicMock()
        self.conn.wvm.lookupByUUIDString.side_effect = missing()
        self.conn.wvm.listAllNetworks.return_value = []
        for patcher in (patch("computes.lost.ssh", return_value=["sh", "-s"]), patch("computes.lost.wvmInstances", return_value=self.conn),
                        patch.object(Compute, "status", property(lambda host: host.name != "kvm01")), patch("computes.lost.socket.create_connection", side_effect=OSError),
                        patch("computes.lost.SHARED", self.kind())):
            patcher.start()
            self.addCleanup(patcher.stop)

    def kind(self):
        import subprocess
        return {subprocess.run(["stat", "-f", "-c", "%T", self.disk.name], capture_output=True, text=True).stdout.strip()}

    def away(self, minutes):
        HostSample.objects.all().delete()
        for online, ago in ((True, minutes + 5), (False, minutes), (False, 0)):
            row = HostSample.objects.create(compute=self.a, online=online)
            HostSample.objects.filter(pk=row.pk).update(at=timezone.now() - timedelta(minutes=ago))

    def save(self, more=""):
        SavedConfig.objects.all().delete()
        SavedConfig.objects.create(instance=self.vm, xml=XML.format(uuid=self.vm.uuid, disk=self.disk.name, more=more), digest="x")

    def ready(self):
        return lost.ready(self.vm, lost.latest_xml(self.vm), self.b, lost.lost_since(self.a))

    def test_the_definition_it_starts_with(self):
        xml = self.ready()
        self.assertNotIn("x.iso", xml)
        self.assertRegex(xml, 'passwd="[A-Za-z0-9]{8}"')
        self.assertIn(self.disk.name, xml)

    def test_a_disk_written_since_is_refused(self):
        os.utime(self.disk.name)
        with self.assertRaisesMessage(OperationError, "may still run there"):
            self.ready()

    def test_what_cannot_start_elsewhere(self):
        for more, why in (("<tpm><backend type='emulator'/></tpm>", "TPM"), ("<hostdev/>", "device of its host"), ("<disk type='block'><source dev='/dev/x'/></disk>", "not set up as a file"),
                          ("<interface type='network'><source network='dmz'/></interface>", "dmz"), ("<interface type='bridge'><source bridge='br77'/></interface>", "br77")):
            with self.subTest(why=why):
                self.save(more)
                with self.assertRaisesMessage(OperationError, why):
                    self.ready()
        self.save()
        with patch("computes.lost.SHARED", {"nfs-of-another"}), self.assertRaisesMessage(OperationError, "not on storage that hosts share"):
            self.ready()
        self.conn.wvm.lookupByUUIDString.side_effect = None
        with self.assertRaisesMessage(OperationError, "has this VM already"):
            self.ready()

    def test_a_host_that_may_run_is_refused(self):
        self.away(2)
        with self.assertRaisesMessage(OperationError, "not been away for three minutes"):
            lost.refuse_alive(self.a)
        self.away(5)
        with patch("computes.lost.socket.create_connection"), self.assertRaisesMessage(OperationError, "still answers"):
            lost.refuse_alive(self.a)
        with patch("computes.lost.socket.create_connection", side_effect=ConnectionRefusedError), self.assertRaisesMessage(OperationError, "still answers"):
            lost.refuse_alive(self.a)
        HostSample.objects.create(compute=self.a, online=True)
        self.assertIsNone(lost.lost_since(self.a))

    def job(self):
        return Operation.objects.create(kind="instance.start_elsewhere", user=self.admin, username="lost_admin", state=Operation.RUNNING, submission_key="k" * 12,
                                        resource="instance:x", resource_label="kvm01/app", params={"instance": self.vm.pk, "source": self.a.pk, "target": self.b.pk},
                                        intent={"uuid": self.vm.uuid, "target_name": "kvm02"})

    def test_the_job_starts_it_and_moves_the_record(self):
        HostPower.objects.create(compute=self.a, running=[self.vm.uuid, "other"], autostart=[self.vm.uuid])
        proxy = MagicMock()
        with patch("computes.jobs.wvmConnect", return_value=proxy), patch("computes.lost.time.sleep"):
            StartElsewhere().run(self.job(), MagicMock())
        dom = proxy.wvm.defineXML.return_value
        dom.create.assert_called_once()
        dom.setAutostart.assert_called_once_with(1)
        self.vm.refresh_from_db()
        self.assertEqual(self.vm.compute, self.b)
        self.assertEqual(LostStart.objects.get().source, self.a)
        self.assertEqual(HostPower.objects.get().running, ["other"])

    def test_one_that_does_not_start_leaves_nothing(self):
        proxy = MagicMock()
        dom = proxy.wvm.defineXML.return_value
        dom.create.side_effect = libvirt.libvirtError("Failed to get write lock")
        dom.isActive.return_value, dom.XMLDesc.return_value = False, "<domain/>"
        with patch("computes.jobs.wvmConnect", return_value=proxy), self.assertRaises(libvirt.libvirtError):
            StartElsewhere().run(self.job(), MagicMock())
        dom.undefineFlags.assert_called_once()
        self.vm.refresh_from_db()
        self.assertEqual(self.vm.compute, self.a)
        self.assertFalse(LostStart.objects.exists())

    def test_its_tpm_comes_from_the_backup_and_goes_if_it_does_not_start(self):
        self.save("<tpm model='tpm-crb'><backend type='emulator' version='2.0'/></tpm>")
        proxy = MagicMock()
        dom = proxy.wvm.defineXML.return_value
        dom.create.side_effect = libvirt.libvirtError("no")
        dom.isActive.return_value, dom.XMLDesc.return_value = False, "<domain><tpm/></domain>"
        with patch("computes.jobs.wvmConnect", return_value=proxy), patch("computes.lost.tpm_backup", return_value=object()), \
                patch("computes.lost.tpm_of_backup", return_value={"tpm2-00.permall": b"x"}), patch("computes.lost.put_tpm") as put, self.assertRaises(libvirt.libvirtError):
            StartElsewhere().run(self.job(), MagicMock())
        put.assert_called_once_with(proxy, self.vm.uuid, {"tpm2-00.permall": b"x"})
        self.assertTrue(dom.undefineFlags.call_args.args[0] & libvirt.VIR_DOMAIN_UNDEFINE_TPM)

    def send(self, **data):
        return self.client.post(reverse("host_failure", args=[self.a.pk]), {"vm": self.vm.pk, f"target-{self.vm.pk}": self.b.pk, "submission_key": "a" * 32, **data})

    def test_the_form_asks_for_the_name_and_that_it_is_off(self):
        self.send(name="kvm01")
        self.send(off="yes", name="kvm02")
        with patch("computes.lost.socket.create_connection"):
            self.send(off="yes", name="kvm01")
        self.assertFalse(Operation.objects.filter(kind="instance.start_elsewhere").exists())
        self.a.refresh_from_db()
        self.assertFalse(self.a.maintenance)
        self.send(off="yes", name="kvm01")
        self.assertEqual(Operation.objects.get(kind="instance.start_elsewhere").params["target"], self.b.pk)
        self.a.refresh_from_db()
        self.assertTrue(self.a.maintenance)

    def test_the_page_of_a_lost_host(self):
        HostPower.objects.create(compute=self.a, running=[self.vm.uuid])
        with patch("computes.lost._others", return_value=([self.b], {self.b.pk: 8 << 20})):
            page = self.client.get(reverse("host_failure", args=[self.a.pk]))
        self.assertContains(page, "Start the chosen VMs")
        self.assertContains(page, f'name="target-{self.vm.pk}"')
        self.assertContains(self.client.get(reverse("overview", args=[self.a.pk])), "Start its VMs on another host")

    def test_when_it_is_back_nothing_starts_there_and_the_copies_go(self):
        LostStart.objects.create(uuid=self.vm.uuid, name="app", source=self.a, target=self.b)
        LostStart.objects.create(uuid="gone", name="gone", source=self.a, target=self.b)
        dom, proxy = MagicMock(), MagicMock()
        dom.UUIDString.return_value, dom.isActive.return_value, dom.autostart.return_value = self.vm.uuid, True, 1
        proxy.wvm.listAllDomains.return_value = [dom]
        proxy.wvm.lookupByUUIDString.return_value = dom
        with patch.object(Compute, "proxy", proxy), patch.object(Compute, "status", True), patch("instances.monitoring.event") as told:
            lost.note(self.a)
            lost.note(self.a)
            dom.setAutostart.assert_called_with(0)
            told.assert_called_once()
            url = reverse("host_failure", args=[self.a.pk])
            self.client.post(url, {"clean": "1"})
            dom.undefineFlags.assert_not_called()
            dom.isActive.return_value = False
            self.client.post(url, {"clean": "1"})
            dom.undefineFlags.assert_called_once()
        self.assertFalse(LostStart.objects.filter(cleared_at=None).exists())

    def test_the_largest_are_placed_first_and_kept_apart(self):
        from computes.apart import Apart
        allowed = {vm: [1, 2] for vm in "abcd"}
        plan = lost.place([("a", 6), ("b", 5), ("c", 4), ("d", 3)], {1: 10, 2: 6}, allowed, Apart([], {}))
        self.assertEqual(plan, {"a": 1, "b": 2, "c": 1})
        plan = lost.place([("a", 2), ("b", 2)], {1: 10, 2: 5}, allowed, Apart([["a", "b"]], {"a": 0, "b": 0}))
        self.assertEqual(plan, {"a": 1, "b": 2})
