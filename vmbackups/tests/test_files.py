"""Single files out of a backup (vmbackups.files): what the host is asked, and what its answers become."""
import sys
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils.http import urlencode

from computes.models import Compute
from logs.models import Logs
from vmbackups import files
from vmbackups.models import Backup, BackupFile, BackupTarget, BackupTargetPool
from vrtManager.util import OperationError

LISTING = """total 32
drwxr-xr-x 4 0 0  4096 Dec 24 14:28 .
drwxr-xr-x 7 0 0  4096 Dec 24 14:28 ..
-rw-r--r-- 1 0 0    21 Dec 24  2025 a & b.txt
lrwxrwxrwx 1 0 0    10 Dec 24 14:28 link -> /etc/hosts
brw-rw---- 1 0 6 8, 0 Dec 24 14:28 sda
drwxr-xr-x 2 0 0  4096 Dec 24 14:28 Zoo
"""
# in the place of ssh: tells what it was asked, and answers as the command wants
FAKE = """
import sys
asked = sys.stdin.read(); open(sys.argv[1], "a").write(asked + "\\n===\\n")
mode, line = sys.argv[2], asked.splitlines()[-1]
if mode == "missing": sys.exit(97)
if mode == "refused": sys.exit(255)
if mode == "bare" and " -i " in line: sys.stderr.write("guestfish: no operating system was found on this disk\\n"); sys.exit(1)
if "list-filesystems" in line: print("/dev/sda1: ext4\\n/dev/sda2: swap\\nbtrfsvol:/dev/sda3/@/home: btrfs")
elif " ll " in line and "/nope" in line: sys.stderr.write("libguestfs: error: ll: /nope: No such file or directory\\n"); sys.exit(1)
elif " ll " in line: print(%r, end="")
elif "tar-out" in line: sys.stdout.write("tar")
else: sys.stdout.write("x" * 600000)
""" % LISTING


class PathTests(SimpleTestCase):
    def test_a_path_stays_in_the_file_system(self):
        self.assertEqual([files.clean(path) for path in ("", "/", "//a/./b/", "/a/../../b", "a")], ["/", "/", "/a/b", "/b", "/a"])
        with self.assertRaises(OperationError):
            files.clean("/a\0b")

    def test_what_is_typed_is_one_word(self):
        script = files._script([("/pool/a b.qcow2", "qcow2")], "/dev/sda1", "ll", "/$(reboot) 'x'").decode()
        self.assertIn("""--format=qcow2 -a '/pool/a b.qcow2' run : mount-ro /dev/sda1 / : ll '/$(reboot) '"'"'x'"'"''""", script)


class FileTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser("boss"))
        self.host = Compute.objects.create(name="h1", hostname="192.0.2.61", login="u", type=2)
        target = BackupTarget.objects.create(name="nfs1")
        BackupTargetPool.objects.create(target=target, compute=self.host, pool="b1", pool_uuid="u")
        self.backup = Backup.objects.create(target=target, vm_uuid="u1", vm_name="vm1", compute_name="h1", state=Backup.READY)
        BackupFile.objects.create(backup=self.backup, role=BackupFile.DISK, dev="vda", volume="v-vda.qcow2", format="qcow2")
        import tempfile
        self.asked = tempfile.NamedTemporaryFile("r")
        self.addCleanup(self.asked.close)
        pool = MagicMock()
        pool.storageVolLookupByName.side_effect = lambda name: MagicMock(path=lambda: "/backups/" + name)
        self.mode = "fine"
        for patcher in (patch("vmbackups.files.target_pool", return_value=pool), patch("vmbackups.files.wvmConnect"),
                        patch("vmbackups.files.ssh", side_effect=lambda host: [sys.executable, "-c", FAKE, self.asked.name, self.mode])):
            patcher.start()
            self.addCleanup(patcher.stop)

    def get(self, name="browse", **query):
        return self.client.get(reverse(f"vmbackups:{name}", args=[self.backup.uuid]) + "?" + urlencode(query), follow=True)

    def test_a_folder_is_listed(self):
        self.get()  # the page alone asks no host
        self.assertEqual(self.asked.read(), "")
        page = self.get(path="/srv")
        self.assertEqual([(row["name"], row["kind"], row["size"]) for row in page.context["entries"]], [("Zoo", "d", 4096), ("a & b.txt", "-", 21), ("link", "l", 10)])
        self.assertContains(page, "path=%2Fsrv%2Fa%20%26%20b.txt")
        self.assertIn("guestfish --ro -i --format=qcow2 -a /backups/v-vda.qcow2 ll /srv", self.asked.read())

    def test_a_disk_without_a_system_shows_its_file_systems(self):
        self.mode = "bare"
        page = self.get(path="/")
        self.assertContains(page, "choose a file system")
        self.assertEqual(page.context["systems"], [("/dev/sda1", "ext4"), ("btrfsvol:/dev/sda3/@/home", "btrfs")])
        self.assertTrue(self.get(fs="btrfsvol:/dev/sda3/@/home", path="/").context["entries"])
        self.asked.read()
        self.assertContains(self.get(fs="/dev/sda1; reboot", path="/"), "not a file system")
        self.assertEqual(self.asked.read(), "")

    def test_files_and_folders_are_downloaded(self):
        answer = self.get("download_file", path="/srv/a & b.txt")
        self.assertEqual(len(b"".join(answer.streaming_content)), 600000)
        self.assertEqual(answer["Content-Disposition"], 'attachment; filename="a & b.txt"')
        answer = self.get("download_file", path="/srv", folder=1)
        self.assertEqual((b"".join(answer.streaming_content), answer["Content-Disposition"]), (b"tar", 'attachment; filename="srv.tar.gz"'))
        self.assertIn("tar-out /srv - compress:gzip", self.asked.read())
        self.assertTrue(Logs.objects.filter(message__contains="download /srv of").exists())

    def test_what_goes_wrong_is_said(self):
        self.assertContains(self.get(path="/nope"), "No such file or directory")
        self.mode = "missing"
        self.assertContains(self.get(path="/"), "guestfish is not installed on h1")
        self.mode = "refused"
        self.assertContains(self.get(path="/"), "No host with the backup")
        Compute.objects.update(type=4)
        self.assertContains(self.get(path="/"), "No host that the panel reaches over SSH")
        self.client.force_login(User.objects.create_user("plain"))
        self.assertEqual(self.get("download_file", path="/x").status_code, 403)
