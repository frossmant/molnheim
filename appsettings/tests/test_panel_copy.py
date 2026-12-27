"""The second place of the panel's own backup: packed and encrypted so that openssl alone opens it, and what the page and the Health page say."""
import json
import shutil
import subprocess
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse

from appsettings import panel_copy
from appsettings.integrity import MANIFEST, checksums, verify
from appsettings.management.commands.backup import Command
from appsettings.models import PanelBackup
from appsettings.panel_backup import second_place, trouble
from appsettings.settings import app_settings, get_settings
from computes.models import Compute
from operations.utils import words
from vmbackups.models import BackupTarget, BackupTargetPool
from vrtManager.util import OperationError

PASSWORD = "correct horse battery"


class CopyTests(TestCase):
    def setUp(self):
        get_settings()
        self.boss = get_user_model().objects.create_superuser("operator")
        self.client.force_login(self.boss)
        self.target = BackupTarget.objects.create(name="nas")
        self.host = Compute.objects.create(name="kvm1", hostname="kvm1", login="root", type=2)
        BackupTargetPool.objects.create(target=self.target, compute=self.host, pool="backups", pool_uuid="u")
        PanelBackup.objects.update_or_create(pk=1, defaults={"copy": {"target": self.target.pk, "since": 1}, "copy_password": PASSWORD})
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.folder = self.tmp / "molnheim-backup-20261226-031500"
        (self.folder / "ssh").mkdir(parents=True)
        (self.folder / "ssh" / "id_ed25519").write_text("private")
        (self.folder / "secret_key").write_text("key")
        (self.folder / MANIFEST).write_text(json.dumps(checksums(self.folder)))

    @unittest.skipUnless(shutil.which("openssl"), "needs openssl")
    def test_openssl_opens_it(self):
        (self.tmp / "copy").write_bytes(panel_copy.pack(self.folder, PASSWORD))
        self.assertNotIn(b"private", (self.tmp / "copy").read_bytes())

        def opened(password):
            return subprocess.run(["openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "600000", "-md", "sha256", "-in", str(self.tmp / "copy"), "-out", str(self.tmp / "r.tar.gz"), "-pass", f"pass:{password}"],
                                  capture_output=True).returncode
        self.assertEqual(opened(PASSWORD), 0)
        (self.tmp / "back").mkdir()
        subprocess.run(["tar", "-xzf", str(self.tmp / "r.tar.gz"), "-C", str(self.tmp / "back")], check=True)
        verify(self.tmp / "back")
        self.assertEqual((self.tmp / "back/ssh/id_ed25519").read_text(), "private")

    def lay(self, _conn, _pool, _name, data, *_args):
        self.lies = data

    def run_copy(self, status=True, names=(), opens=None, wrong=(), size=1, run=None):
        pool = MagicMock(**{"listVolumes.return_value": list(names), "storageVolLookupByName.return_value.info.return_value": [0, size, 0]})
        with patch.object(Compute, "status", status), patch("vrtManager.connection.wvmConnect"), patch("vrtManager.backup.target_pool", return_value=pool) as asked, \
                patch("vrtManager.backup.put_file", side_effect=self.lay) as put, patch("vrtManager.backup.get_file", side_effect=lambda *_args: opens or self.lies) as self.get, \
                patch("appsettings.panel_copy.trial", return_value={"wrong": wrong}) as self.trial, patch("vrtManager.backup.remove_files") as removed, patch("appsettings.panel_copy.alert") as alert:
            (run or panel_copy.run)(self.folder, 2)
        self.asked, self.put, self.removed, self.alert = asked, put, removed, alert
        return PanelBackup.objects.get(pk=1).copy

    def test_the_newest_is_copied_once_and_old_ones_go(self):
        old = [f"molnheim-panel-202612{day}-031500.tar.gz.enc" for day in (24, 25, 26)]
        kept = self.run_copy(names=[*old, "vm1.qcow2"])
        self.assertEqual((kept["name"], kept["error"]), (self.folder.name, []))
        self.assertEqual((self.put.call_args.args[2], self.put.call_args.args[5]), (old[2], "0600"))
        self.assertEqual(self.removed.call_args.args[1], old[:1])
        self.run_copy()
        self.put.assert_not_called()

    def test_the_backup_command_loads_the_settings_itself(self):
        run = panel_copy.run
        with patch.dict(vars(app_settings), clear=True), patch("appsettings.management.commands.backup.archives", return_value=[self.folder.name]), \
                patch.object(panel_copy, "run", side_effect=lambda _folder, _keep: self.assertEqual(self.run_copy(run=run)["error"], [])) as ran:
            Command.copy_elsewhere(self.tmp, 2)  # cron starts it as a process of its own
        ran.assert_called_once()

    def test_what_fails_is_told_once_and_tried_again(self):
        self.assertIn("No host of the backup target nas answers", words(self.run_copy(status="down")["error"]))
        self.alert.assert_called_once()
        self.assertIn("not copied to its second place", words(trouble()))
        self.run_copy()
        self.put.assert_not_called()  # an hour later
        row = PanelBackup.objects.get(pk=1)
        row.copy["tried"] = time.time() - 4000
        row.save()
        self.assertEqual(self.run_copy()["error"], [])
        self.assertTrue(self.alert.call_args.kwargs["resolved"])
        PanelBackup.objects.update(copy={"target": 999})
        self.assertIn("is gone", words(self.run_copy()["error"]))

    def test_the_copy_is_opened_each_month(self):
        kept = self.run_copy()
        self.trial.assert_called_once()
        self.assertGreater(kept["opened"], time.time() - 60)
        self.run_copy()
        self.trial.assert_not_called()
        PanelBackup.objects.update(copy={**kept, "opened": time.time() - 31 * 86400})
        again = self.run_copy()
        self.put.assert_not_called()  # it lies there already
        self.trial.assert_called_once()
        self.assertEqual(again["at"], kept["at"])
        for opens, wrong, told in ((panel_copy.pack(self.folder, "another password"), (), "cannot be opened"), (b"Salted__short", (), "cannot be opened"), (None, [{"text": "Its database is damaged.", "values": {}}], "damaged")):
            PanelBackup.objects.update(copy={**{key: value for key, value in kept.items() if key != "sum"}, "opened": 0})  # as one of before sums were kept
            failed = self.run_copy(opens=opens, wrong=wrong)
            self.assertIn(told, words(failed["error"]))
            self.assertEqual(failed["name"], "")  # written anew the next time

    def test_another_file_in_its_place_is_not_opened(self):
        kept = self.run_copy()
        self.assertEqual(kept["size"], len(self.lies))
        for opens, size in ((self.lies[:-1] + bytes([self.lies[-1] ^ 1]), 1), (None, kept["size"] + 1)):
            PanelBackup.objects.update(copy={**kept, "opened": 0})
            with patch("appsettings.panel_copy.unpack") as unpacked:
                failed = self.run_copy(opens=opens, size=size)
            self.assertIn("not the one the panel wrote", words(failed["error"]))
            unpacked.assert_not_called()
        self.get.assert_not_called()  # the larger one is not even read

    def test_the_form(self):
        url = reverse("vmbackups:panel")
        PanelBackup.objects.update(copy={}, copy_password="")
        self.assertFalse(second_place())
        self.assertContains(self.client.post(url, {"copy": "1", "copy-target": self.target.pk}), "Choose a password")
        self.assertRedirects(self.client.post(url, {"copy": "1", "copy-target": self.target.pk, "copy-password": PASSWORD}), url, fetch_redirect_response=False)
        row = PanelBackup.objects.get(pk=1)
        self.assertEqual((row.copy["target"], row.copy_password), (self.target.pk, PASSWORD))
        page = self.client.get(url)
        self.assertContains(page, "within a minute")
        self.assertNotContains(page, PASSWORD)
        self.client.post(url, {"copy": "1", "copy-target": "", "copy-password": ""})
        self.assertFalse(second_place())
        user = get_user_model().objects.create_user("plain")
        user.user_permissions.add(Permission.objects.get(codename="manage_panel_backup"))
        self.client.force_login(user)
        self.assertNotContains(self.client.get(url), "second-place")
        self.assertEqual(self.client.post(url, {"copy": "1", "copy-target": self.target.pk, "copy-password": PASSWORD}).status_code, 403)
        self.assertFalse(second_place())

    def test_a_target_that_answers_wrong(self):
        with patch("appsettings.panel_copy._put", side_effect=OperationError("Storage pool is full")):
            self.assertIn("full", words(self.run_copy()["error"]))
