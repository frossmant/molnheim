"""The UEFI settings and the TPM of VMs that are to start on another host: read by the real script, kept encrypted, and used when the host is lost."""
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import libvirt
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from computes import lost, redundancy
from computes.models import Cluster, Compute
from instances import restart_copy
from instances.models import Instance, RestartCopy, SavedConfig

XML = """<domain type='kvm'><name>win</name><uuid>{uuid}</uuid><memory unit='KiB'>4194304</memory><os><type arch='x86_64' machine='q35'>hvm</type>
<nvram template='/usr/share/x.fd'>{nvram}</nvram></os><devices><tpm model='tpm-crb'><backend type='emulator' version='2.0'/></tpm></devices></domain>"""


class CopyTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.a, self.b = (Compute.objects.create(name=name, hostname=name, type=2, bmc_address=f"192.0.2.{name[-1]}", cluster="lab") for name in ("kvm01", "kvm02"))
        self.group(False)
        self.vm = Instance.objects.create(name="win", compute=self.a, uuid="00000000-0000-4000-8000-000000000007", remote_restart=True)
        (self.root / "nvram").mkdir()
        self.nvram, self.tpm = self.root / "nvram" / "win's VARS.fd", self.root / "swtpm" / self.vm.uuid / "tpm2"
        self.tpm.mkdir(parents=True)
        self.nvram.write_bytes(b"boot order" * 1000)
        (self.tpm / "tpm2-00.permall").write_bytes(b"\0secret\xff")
        (self.tpm / ".lock").write_bytes(b"")
        SavedConfig.objects.create(instance=self.vm, digest="x", xml=XML.format(uuid=self.vm.uuid, nvram=self.nvram))
        for patcher in (patch.object(restart_copy, "NVRAM_DIR", str(self.root / "nvram")), patch.object(restart_copy, "SWTPM_DIR", str(self.root / "swtpm")),
                        patch.object(restart_copy, "ssh", return_value=["sh", "-s"]), patch.object(Compute, "status", True)):
            self.enterContext(patcher)

    def group(self, everyone):
        group = {"name": "All", "mode": "pool", "same": False, "both": False, "everyone": everyone, "room": False, "sides": [{"hosts": [self.a.pk, self.b.pk]}]}
        Cluster.objects.filter(name="lab").update(redundancy=[group], failover={"All": ["All"]})
        redundancy.tidy()

    def look(self):
        RestartCopy.objects.update(tried_at=timezone.now() - restart_copy.EVERY)
        for host, vms in restart_copy.wanted().items():
            restart_copy.look(host, vms)
        return RestartCopy.objects.filter(instance=self.vm).first()

    def test_both_are_read_and_kept_encrypted(self):
        copy = self.look()
        self.assertEqual((copy.error, restart_copy.nvram_of(self.vm.uuid)[0]), ([], b"boot order" * 1000))
        self.assertEqual(restart_copy.tpm_of(self.vm.uuid)[0], {"tpm2-00.permall": b"\0secret\xff"})
        with connection.cursor() as cursor:
            cursor.execute("SELECT files FROM instances_restartcopy")
            self.assertTrue(cursor.fetchone()[0].startswith("sealed1:"))
        # what did not change is not sent again; what did is
        with patch.object(restart_copy, "fetch", wraps=restart_copy.fetch) as fetch:
            self.look()
            self.assertEqual(fetch(self.a, fetch.call_args.args[1])[self.vm.uuid]["nvram"], ("same",))
        self.nvram.write_bytes(b"another")
        self.look()
        self.assertEqual(restart_copy.nvram_of(self.vm.uuid)[0], b"another")

    def test_a_host_that_tells_nothing_leaves_what_is_kept(self):
        self.look()
        before = RestartCopy.objects.get().at
        self.nvram.unlink()
        self.assertIn("no file with its UEFI settings", str(restart_copy.told(self.look().error)))
        with patch.object(restart_copy, "ssh", return_value=["false"]):
            self.assertIn("could not be asked", str(restart_copy.told(self.look().error)))
        with patch.object(restart_copy, "ssh", return_value=["sh", "-c", "echo refused"]):
            self.assertIn("as root", str(restart_copy.told(self.look().error)))
        self.assertEqual(RestartCopy.objects.get().at, before)
        self.assertIsNotNone(restart_copy.nvram_of(self.vm.uuid))

    def test_one_that_never_started_misses_nothing(self):
        self.nvram.unlink()
        (self.tpm / "tpm2-00.permall").unlink()
        Instance.objects.update(running_id="")
        self.vm.refresh_from_db()
        self.assertEqual(self.look().error, [])
        self.assertTrue(all(good for good, _text in restart_copy.state(self.vm)))
        self.assertIsNone(lost.stays(self.vm.saved_configs.get().xml, self.vm.uuid))
        self.assertEqual(lost.tpm_for(None, self.b, self.vm.uuid), {})
        Instance.objects.update(running_id="1:5")  # it was started since: it has something now
        self.assertIsNotNone(lost.stays(self.vm.saved_configs.get().xml, self.vm.uuid))
        self.vm.refresh_from_db()
        self.assertIn("no file", str(restart_copy.told(self.look().error)))

    def test_only_of_those_that_are_to_start_elsewhere(self):
        self.look()
        Instance.objects.update(remote_restart=None)
        self.assertEqual(restart_copy.wanted(), {})
        self.group(True)
        Instance.objects.update(remote_restart=False)
        self.assertEqual(restart_copy.wanted(), {})  # it stays on its host
        Instance.objects.update(remote_restart=None)
        self.assertEqual([vm.name for vms in restart_copy.wanted().values() for vm in vms], ["win"])
        Cluster.objects.create(name="elsewhere", datacenter="Default")
        Compute.objects.filter(pk=self.b.pk).update(cluster="elsewhere")
        redundancy.tidy()
        restart_copy.run()  # no other host: the secrets go
        self.assertFalse(RestartCopy.objects.exists())

    def test_it_is_told_in_the_vm_s_settings(self):
        texts = [text for _good, text in restart_copy.state(self.vm)]
        self.assertIn("TPM not saved yet", texts)
        self.assertTrue(any("neither the panel nor a backup" in str(text) for text in texts))
        self.look()
        self.assertTrue(all(good for good, _text in restart_copy.state(self.vm)))

    def test_it_starts_with_them(self):
        self.look()
        conn, pool, xml = MagicMock(), MagicMock(), self.vm.saved_configs.get().xml
        conn._nvram_pool.return_value.__enter__.return_value = pool
        with patch("vrtManager.connection.NVRAM_DIR", str(self.root / "nvram")), patch("computes.lost.ssh", return_value=["sh", "-c", "echo xfs"]), \
                patch("vmbackups.jobs._owner", return_value=(107, 107)):
            pool.listVolumes.return_value = []
            _xml, made = lost.put_nvram(conn, self.b, self.vm.uuid, xml)
            self.assertEqual(made, str(self.nvram))
            self.assertEqual(conn.upload_volume.call_args.args[1:], (self.nvram.name, b"boot order" * 1000))
            pool.listVolumes.return_value = [self.nvram.name]  # maybe another VM's
            changed, made = lost.put_nvram(conn, self.b, self.vm.uuid, xml)
            self.assertTrue(made.endswith("VARS-00000000.fd"))
            self.assertIn(made.rpartition("/")[2], changed)
        with patch("computes.lost.ssh", return_value=["sh", "-c", "echo nfs"]):  # the hosts share the directory
            self.assertEqual(lost.put_nvram(conn, self.b, self.vm.uuid, xml), (xml, None))
        self.assertEqual(lost.tpm_for(conn, self.b, self.vm.uuid), {"tpm2-00.permall": b"\0secret\xff"})
        self.assertIsNone(lost.stays(xml, self.vm.uuid))
        with patch("computes.lost.tpm_backup") as backup, patch("computes.lost.tpm_of_backup", return_value={"newer": b""}):
            backup.return_value.created_at = timezone.now()
            self.assertEqual(lost.tpm_for(conn, self.b, self.vm.uuid), {"newer": b""})

    def test_a_start_that_fails_takes_the_file_away(self):
        from computes.jobs import StartElsewhere

        dom = MagicMock()
        dom.isActive.return_value, dom.XMLDesc.return_value = False, "<domain/>"
        StartElsewhere.take_back(dom, True)
        self.assertEqual(dom.undefineFlags.call_args.args[0], libvirt.VIR_DOMAIN_UNDEFINE_NVRAM)

    def test_turning_it_off_from_the_list_keeps_the_place(self):
        self.client.force_login(get_user_model().objects.create_superuser("copy_admin"))
        page = self.client.post(reverse("instances:bulk_restart"), {"action": "restart_off", "vm": self.vm.pk, "next": "/instances/?cluster=lab"})
        self.assertRedirects(page, "/instances/?cluster=lab", fetch_redirect_response=False)
