"""The wastebasket, end days, hiding findings, growing a file system in the guest, and the lists as CSV."""
import base64
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from libvirt import VIR_DOMAIN_UNDEFINE_KEEP_NVRAM, VIR_DOMAIN_UNDEFINE_KEEP_TPM, VIR_DOMAIN_UNDEFINE_NVRAM, VIR_ERR_NO_DOMAIN, VIR_ERR_NO_STORAGE_VOL, libvirtError

from accounts.models import UserInstance
from computes.models import Compute, Tag
from instances import expiry, grow, snooze, wastebasket
from instances.attention import found
from instances.jobs import DeleteInstance
from instances.models import BinnedVM, Instance, InstanceTombstone, SavedConfig, Snooze, VMSample
from operations.models import Alert, NotifyTarget, Operation
from vrtManager.util import OperationError

UUID = "11111111-2222-3333-4444-555555555555"
XML = f"<domain><name>app</name><uuid>{UUID}</uuid><vcpu>2</vcpu><memory unit='KiB'>2097152</memory><os><nvram>/n</nvram></os><devices><tpm><backend type='emulator'/></tpm></devices></domain>"


def missing(code):
    error = libvirtError("gone")
    error.err = (code, 0, "gone", 0, None, None, None, 0, 0)
    return error


class Base(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("bin_admin", "a@example.com", "x")
        self.owner = get_user_model().objects.create_user("bin_owner", "o@example.com", "x")
        self.client.force_login(self.admin)
        self.host = Compute.objects.create(name="kvm01", hostname="192.0.2.1", type=2, customer="Org", datacenter="S", cluster="C")
        self.vm = Instance.objects.create(name="app", compute=self.host, uuid=UUID)


class WastebasketTests(Base):
    def setUp(self):
        super().setUp()
        self.vm.tags.add(Tag.objects.create(name="web"))
        UserInstance.objects.create(user=self.owner, instance=self.vm)
        self.proxy = MagicMock()
        self.proxy.split_disk_paths_by_use.return_value = (["/p/a.qcow2"], [])
        self.proxy.instance.isActive.return_value = False
        self.proxy.instance.XMLDesc.return_value = XML
        self.proxy.instance.autostart.return_value = 1
        self.proxy.instance.listAllSnapshots.return_value = []
        self.proxy.wvm.getLibVersion.return_value = 12004000
        self.proxy.get_volume_by_path.return_value.info.return_value = [0, 10, 7]
        for target in ("instances.jobs.wvmInstance", "instances.models.wvmInstance"):
            patch(target, return_value=self.proxy).start()
        self.conn = patch("instances.wastebasket.wvmConnect").start().return_value
        self.conn.wvm.lookupByUUIDString.side_effect = missing(VIR_ERR_NO_DOMAIN)
        self.conn.wvm.listAllDomains.return_value = []
        self.conn.wvm.getLibVersion.return_value = 12004000
        self.conn.paths_in_use.return_value = set()
        self.conn.backing_path.return_value = None
        self.addCleanup(patch.stopall)

    def op(self, **params):
        return SimpleNamespace(params=params, intent={"compute": self.host.pk, "uuid": UUID, "name": "app", "shared": []}, user=self.admin, username="bin_admin", client_ip=None)

    def delete(self):
        with patch.object(Instance, "memory", 2048), patch.object(Instance, "disks", [{"size": 5 << 30}]):
            result = DeleteInstance().run(self.op(instance=self.vm.pk, delete_disk=True, delete_nvram=True, keep_days=7), MagicMock())
        return BinnedVM.objects.get(), result

    def test_it_goes_and_comes_back_as_it_was(self):
        row, _result = self.delete()
        flags = self.proxy.delete.call_args.args[0]
        self.assertTrue(flags & VIR_DOMAIN_UNDEFINE_KEEP_NVRAM and flags & VIR_DOMAIN_UNDEFINE_KEEP_TPM and not flags & VIR_DOMAIN_UNDEFINE_NVRAM)
        self.assertEqual((row.files, row.size, row.ready, row.xml), (["/p/a.qcow2"], 7, True, XML))
        self.assertFalse(Instance.objects.exists())
        self.conn.get_volume_by_path.assert_not_called()
        self.assertContains(self.client.get(reverse("instances:wastebasket")), "app")
        self.assertContains(self.client.get(reverse("instances:index")), "Wastebasket")
        wastebasket.PutBack().run(self.op(binned=row.pk), MagicMock())
        self.conn.wvm.defineXML.assert_called_once_with(XML)
        self.conn.wvm.defineXML.return_value.setAutostart.assert_called_once_with(1)
        vm = Instance.objects.get(uuid=UUID)
        self.assertEqual(([tag.name for tag in vm.tags.all()], UserInstance.objects.get().user), (["web"], self.owner))
        self.assertFalse(BinnedVM.objects.exists() or InstanceTombstone.objects.exists())

    def test_one_whose_files_are_gone_does_not_come_back(self):
        row, _result = self.delete()
        self.conn.get_volume_by_path.side_effect = missing(VIR_ERR_NO_STORAGE_VOL)
        with self.assertRaisesMessage(OperationError, "/p/a.qcow2"):
            wastebasket.PutBack().run(self.op(binned=row.pk), MagicMock())
        self.conn.wvm.defineXML.assert_not_called()

    def test_its_files_go_but_not_one_that_is_in_use_by_then(self):
        row, _result = self.delete()
        BinnedVM.objects.update(files=["/p/a.qcow2", "/p/b.qcow2"])
        self.conn.paths_in_use.return_value = {"/p/b.qcow2"}
        with patch("instances.wastebasket.utils.paths_used_on_other_computes", return_value=set()):
            result = wastebasket.Empty().run(self.op(binned=row.pk), MagicMock())
        self.conn.get_volume_by_path.assert_called_once_with("/p/a.qcow2")
        self.assertIn("warning", result)
        self.assertIn("wastebasket-" + UUID, self.conn.wvm.defineXML.call_args.args[0])
        self.assertTrue(self.conn.wvm.defineXML.return_value.undefineFlags.call_args.args[0] & VIR_DOMAIN_UNDEFINE_NVRAM)
        self.assertFalse(BinnedVM.objects.exists())

    def test_a_vm_defined_again_keeps_its_files(self):
        row, _result = self.delete()
        self.conn.wvm.lookupByUUIDString.side_effect = None
        wastebasket.Empty().run(self.op(binned=row.pk), MagicMock())
        self.conn.get_volume_by_path.assert_not_called()
        self.assertFalse(BinnedVM.objects.exists())

    def test_when_its_time_is_up_a_job_empties_it(self):
        row, _result = self.delete()
        wastebasket.run()
        self.assertFalse(Operation.objects.filter(kind="instance.purge").exists())
        BinnedVM.objects.update(until=timezone.now())
        wastebasket.run()
        self.assertEqual(Operation.objects.get(kind="instance.purge").params, {"binned": row.pk})

    def test_only_who_deleted_it_and_administrators_see_it(self):
        row, _result = self.delete()
        self.client.force_login(self.owner)
        self.assertNotContains(self.client.get(reverse("instances:wastebasket")), reverse("instances:wastebasket_change", args=[row.pk]))
        self.assertEqual(self.client.post(reverse("instances:wastebasket_change", args=[row.pk]), {"action": "delete"}).status_code, 404)

    def test_an_old_libvirt_would_lose_the_tpm(self):
        self.proxy.wvm.getLibVersion.return_value = 8000000
        with self.assertRaisesMessage(OperationError, "too old"):
            self.delete()
        self.proxy.delete.assert_not_called()


class ExpiryTests(Base):
    @override_settings(EMAIL_HOST="mail.example.com", EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_told_before_and_shut_down_on_the_day(self):
        UserInstance.objects.create(user=self.owner, instance=self.vm)
        NotifyTarget.objects.create(name="x", kind="email", events=["vm.expires"], repeat=0)
        day = timezone.localdate() + timedelta(days=5)
        self.client.post(reverse("instances:set_expiry", args=[self.vm.pk]), {"expires": day.isoformat()})
        expiry.run()
        expiry.run()
        self.assertEqual((Alert.objects.count(), len(mail.outbox), mail.outbox[0].to), (1, 1, ["o@example.com"]))
        self.assertFalse(found()["expired"].exists())
        Instance.objects.update(expires=timezone.localdate())
        proxy = MagicMock()
        proxy.instance.info.return_value = [1]
        proxy.get_status.return_value = 1
        with patch("instances.models.wvmInstance", return_value=proxy), patch.object(Compute, "status", True):
            expiry.run()
            expiry.run()
        self.assertEqual((Alert.objects.count(), Operation.objects.filter(kind="instance.shutdown").count()), (2, 1))
        self.assertContains(self.client.get(reverse("attention")), "Was needed until")
        self.client.post(reverse("instances:set_expiry", args=[self.vm.pk]), {"days": "30"})
        self.vm.refresh_from_db()
        self.assertEqual((self.vm.expires, self.vm.expiry_told), (timezone.localdate() + timedelta(days=30), None))

    def test_a_day_that_was_is_refused_and_owners_do_not_set_it(self):
        self.client.post(reverse("instances:set_expiry", args=[self.vm.pk]), {"expires": "2020-01-01"})
        self.vm.refresh_from_db()
        self.assertIsNone(self.vm.expires)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(reverse("instances:set_expiry", args=[self.vm.pk]), {"expires": "2090-01-01"}).status_code, 403)


class SnoozeTests(Base):
    def test_hidden_with_a_note_and_back_when_its_time_is_up(self):
        Instance.objects.update(expires=timezone.localdate())
        self.assertEqual(found()["expired"].count(), 1)
        self.client.post(reverse("snooze"), {"kind": "expired", "key": self.vm.pk, "title": "app", "days": "7", "note": "asked <the> owner"})
        self.assertEqual(found()["expired"].count(), 0)
        self.assertContains(self.client.get(reverse("attention")), "asked &lt;the&gt; owner")
        Snooze.objects.update(until=timezone.now())
        self.assertEqual(found()["expired"].count(), 1)
        snooze.run()
        self.assertFalse(Snooze.objects.exists())

    def test_a_finding_of_the_rules(self):
        Instance.objects.update(file_systems={"rows": [{"mountpoint": "/", "type": "ext4", "used": 95 << 30, "total": 100 << 30}]})
        with patch.object(Instance, "inst_xml", "<domain><devices/></domain>"):
            self.client.post(reverse("snooze"), {"kind": "finding", "key": f"{self.vm.pk}:fs-/", "title": "x", "days": "1", "note": "later"})
            self.vm.refresh_from_db()
            self.assertIn("fs-/", self.vm.tuning_ack)
            page = self.client.get(reverse("tuning_review", args=[self.vm.pk]), {"tab": "resources"})
            self.assertContains(page, "later")
            Snooze.objects.update(until=timezone.now())
            snooze.run()
            self.vm.refresh_from_db()
            self.assertEqual(self.vm.tuning_ack, {})
            self.client.post(reverse("snooze"), {"kind": "finding", "key": f"{self.vm.pk}:none", "days": "1"})
        self.assertFalse(Snooze.objects.exists())

    def test_what_is_refused(self):
        self.assertEqual(self.client.post(reverse("snooze"), {"kind": "nope", "key": "1", "days": "1"}).status_code, 400)
        self.client.post(reverse("snooze"), {"kind": "jobs", "key": "1", "until": "2020-01-01"})
        self.assertFalse(Snooze.objects.exists())


class GrowTests(SimpleTestCase):
    def grow(self, out, err="", enabled=True):
        def agent(_dom, command, arguments=None, timeout=5):
            if command == "guest-info":
                return {"supported_commands": [{"name": "guest-exec", "enabled": enabled}]}
            if command == "guest-exec":
                self.asked = arguments
                return {"pid": 1}
            return {"exited": True, "out-data": base64.b64encode(out.encode()).decode(), "err-data": base64.b64encode(err.encode()).decode()}
        with patch("instances.grow.agent_command", side_effect=agent):
            return grow.grow(None, "/a b")

    def test_what_the_guest_says(self):
        self.assertTrue(self.grow("grown\n"))
        self.assertEqual((self.asked["path"], self.asked["arg"][0], self.asked["arg"][2:]), ("/bin/sh", "-c", ["sh", "/a b"]))
        self.assertFalse(self.grow("same\n"))
        with self.assertRaisesMessage(OperationError, "sfdisk: no room"):
            self.grow("no table\n", "sfdisk: no room\n")
        with self.assertRaisesMessage(OperationError, "several disks"):
            self.grow("no several\n")
        with self.assertRaisesMessage(OperationError, "could not run"):
            self.grow("", "sh: not found")
        with self.assertRaisesMessage(OperationError, "may not run programs"):
            self.grow("grown", enabled=False)

    def test_only_a_place_in_a_linux_guest(self):
        with self.assertRaises(OperationError):
            grow.GrowFileSystem().normalize({"instance": 1, "place": "C:\\"})


class ExportTests(Base):
    def test_the_lists(self):
        self.vm.name = "=cmd()"
        self.vm.save()
        SavedConfig.objects.create(instance=self.vm, xml=XML, digest="x")
        VMSample.objects.create(instance=self.vm, at=timezone.now(), cpu=50, memory=25, network=3, disk_bytes=2 << 30)
        text = self.client.get(reverse("instances:export_vms")).content.decode()
        self.assertIn("'=cmd()", text)
        self.assertIn("kvm01,Org,S,C,,2,2048,2.0,50.0,25.0,3.0", text)
        text = self.client.get(reverse("export_usage")).content.decode()
        self.assertIn("Org,S,C,30,1,1,2,2.0,2.0,1.0,0.5,3.0,0", text)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse("instances:export_vms")).status_code, 403)
