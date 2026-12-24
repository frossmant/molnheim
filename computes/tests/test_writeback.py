import subprocess
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from computes import hardware, writeback
from computes.models import Compute
from vmbackups.models import BackupTarget, BackupTargetPool
from vrtManager.connection import CONN_SSH


@patch.dict("os.environ", MOLNHEIM_HARDWARE_HOSTS="kvm1")
class WritebackTests(TestCase):
    """The hosts that may keep many GiB of a backup in memory (computes/writeback.py)."""

    def setUp(self):
        self.host = Compute.objects.create(name="kvm1", hostname="kvm1", login="root", type=CONN_SSH)
        self.client.force_login(User.objects.create_superuser("boss"))

    def read(self, limit=0, percent=40, nfs=True):
        writeback.note(self.host, {"bytes": limit, "percent": percent, "memory": 64 << 30, "nfs": nfs})
        self.host.refresh_from_db()
        return writeback.unlimited()

    def test_the_script_reads_this_machine(self):
        text = subprocess.run(["sh", "-s"], input=writeback.READ, capture_output=True, text=True).stdout
        self.assertGreater(writeback.parse(text)["memory"], 1 << 20)
        self.assertEqual(writeback.parse("x\ndirty 0 40 65733440 3\n"),
                         {"bytes": 0, "percent": 40, "memory": 65733440 * 1024, "nfs": True})
        self.assertIsNone(writeback.parse("dirty 40 65733440 3\n"))

    def test_the_probe_carries_it(self):
        with patch("computes.hardware.probe", return_value=("@summary\ndirty 268435456 0 65733440 1\n@sensors\n", "")) as probe:
            data = hardware.collect(self.host)
        self.assertEqual((data["writeback"]["bytes"], data["readings"], data["controller"]), (256 << 20, [], {}))
        self.assertIn("dirty_ratio", probe.call_args.args[1])

    def test_which_hosts_are_told_of(self):
        [row] = self.read()
        self.assertEqual((row["percent"], row["most"], row["backs_up"]), (40, (64 << 30) * 40 // 100, False))
        self.assertEqual(self.read(nfs=False), [])
        self.assertEqual(self.read(limit=256 << 20, percent=0), [])
        self.assertEqual(self.read(limit=1 << 30, percent=0), [])
        self.assertEqual(len(self.read(limit=8 << 30, percent=0)), 1)
        self.assertEqual(self.read(percent=1), [])
        writeback.note(self.host, None)  # not read this time: as last read
        self.assertEqual(self.read(percent=1), [])
        with patch.dict("os.environ", MOLNHEIM_HARDWARE_HOSTS=""):
            self.assertEqual(self.read(), [])

    def test_the_page_tells_and_acknowledges(self):
        self.read()
        page = self.client.get(reverse("attention"))
        self.assertContains(page, 'data-item="unwritten"')
        self.assertContains(page, "vm.dirty_bytes = 268435456")
        self.assertEqual(page.context["items"][0]["level"], "notice")
        BackupTargetPool.objects.create(target=BackupTarget.objects.create(name="nas"), compute=self.host, pool="b", pool_uuid="u")
        self.assertEqual(self.client.get(reverse("attention")).context["items"][0]["level"], "warning")
        self.client.post(reverse("acknowledge_unwritten", args=[self.host.pk]))
        self.host.refresh_from_db()
        self.assertEqual(self.read(), [])
        self.assertEqual(len(self.read(percent=50)), 1)  # another setting is another finding

    def test_hosts_that_are_not_read_are_counted(self):
        self.assertNotContains(self.client.get(reverse("attention")), "MOLNHEIM_HARDWARE_HOSTS")
        Compute.objects.create(name="kvm2", hostname="kvm2", login="root", type=CONN_SSH)
        self.assertContains(self.client.get(reverse("attention")), "checked on 1 of 2 hosts")
