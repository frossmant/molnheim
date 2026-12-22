import datetime
import os
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from appsettings.management.commands.backup import Command
from appsettings.models import PanelBackup


class PanelScheduleTests(TestCase):
    def setUp(self):
        self.url = reverse("vmbackups:panel")
        self.client.force_login(get_user_model().objects.create_superuser("panel-admin", "a@example.org", "pw"))
        self.command = Command()
        patcher = patch.object(self.command, "backup", return_value="verified")
        self.copy = patcher.start()
        self.addCleanup(patcher.stop)

    def test_manual(self):
        self.assertContains(self.client.get(self.url), "Back up now")
        self.client.post(self.url, {"daily": "13:45"})
        self.client.post(self.url, {"run": "1"})
        self.assertContains(self.client.get(self.url), "Backup queued")
        for _ in range(2):
            self.command.run_due(None, 7)
        self.copy.assert_called_once()
        self.assertEqual(PanelBackup.objects.get().status, "done")

    @patch.dict(os.environ, MOLNHEIM_BACKUPS_ENABLED="true")
    @patch("appsettings.management.commands.backup.timezone.localtime")
    def test_once_daily(self, now):
        self.client.post(self.url, {"enabled": "on", "daily": "12:45"})
        for minute in [44, 45, 45, 46]:
            now.return_value = datetime.datetime(2026, 12, 22, 12, minute, tzinfo=datetime.timezone.utc)
            self.command.run_due(None, 7)
        self.copy.assert_called_once()

    def test_admin_only(self):
        self.client.force_login(get_user_model().objects.create_user("ordinary"))
        self.client.post(self.url, {"run": "1"})
        self.assertFalse(PanelBackup.objects.exists())
