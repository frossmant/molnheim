import datetime
import os
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from appsettings.management.commands.backup import Command
from appsettings.models import PanelBackup
from operations.models import Operation


class PanelScheduleTests(TestCase):
    def setUp(self):
        self.url = reverse("vmbackups:panel")
        self.client.force_login(get_user_model().objects.create_superuser("panel-admin", "a@example.org", "pw"))
        self.command = Command()
        patcher = patch.object(self.command, "backup", return_value="verified")
        self.copy = patcher.start()
        self.addCleanup(patcher.stop)

    def test_cli_backup(self):
        import tempfile
        from pathlib import Path
        self.addCleanup(os.umask, os.umask(0o077))
        with tempfile.TemporaryDirectory() as folder, self.settings(BASE_DIR=Path(folder)):
            self.command.create(7)
        op = Operation.objects.get(kind="panel.backup")
        self.assertEqual(op.state, Operation.SUCCEEDED)
        self.assertTrue(op.result["verified"])

    def test_manual(self):
        self.assertContains(self.client.get(self.url), "Back up now")
        self.client.post(self.url, {"daily": "13:45"})
        self.client.post(self.url, {"run": "1"})
        self.assertContains(self.client.get(self.url), "Backup queued")
        for _ in range(2):
            self.command.run_due(None, 7)
        self.copy.assert_called_once()
        self.assertEqual(PanelBackup.objects.get().status, "done")
        op = Operation.objects.get(kind="panel.backup")
        self.assertEqual((op.username, op.state), ("panel-admin", Operation.SUCCEEDED))
        self.assertTrue(op.result["verified"])

    def test_backup_failure(self):
        self.client.post(self.url, {"run": "1"})
        self.copy.side_effect = RuntimeError("private path")
        with self.assertRaises(RuntimeError):
            self.command.run_due(None, 7)
        op = Operation.objects.get(kind="panel.backup")
        self.assertEqual(op.state, Operation.FAILED)
        self.assertNotIn("private path", str(op.error))
        self.assertEqual(PanelBackup.objects.get().status, "failed")

    @patch.dict(os.environ, MOLNHEIM_BACKUPS_ENABLED="true")
    @patch("appsettings.management.commands.backup.timezone.localtime")
    def test_once_daily(self, now):
        self.client.post(self.url, {"enabled": "on", "daily": "12:45"})
        for minute in [44, 45, 45, 46]:
            now.return_value = datetime.datetime(2026, 12, 22, 12, minute, tzinfo=datetime.timezone.utc)
            self.command.run_due(None, 7)
        self.copy.assert_called_once()
        op = Operation.objects.get(kind="panel.backup")
        self.assertEqual((op.user_id, op.state), (None, Operation.SUCCEEDED))

    @patch.dict(os.environ, MOLNHEIM_BACKUPS_ENABLED="true")
    @patch("appsettings.management.commands.backup.timezone.localtime")
    def test_one_missed_at_its_minute_runs_within_six_hours(self, now):
        self.client.post(self.url, {"enabled": "on", "daily": "03:15"})
        for hour, runs in ((3, 0), (9, 0), (8, 1), (8, 1)):
            now.return_value = datetime.datetime(2026, 12, 22, hour, 14 if hour == 3 else 16, tzinfo=datetime.timezone.utc)
            self.command.run_due(None, 7)
            self.assertEqual(self.copy.call_count, runs)

    def test_admin_only(self):
        self.client.force_login(get_user_model().objects.create_user("ordinary"))
        self.client.post(self.url, {"run": "1"})
        self.assertFalse(PanelBackup.objects.exists())
