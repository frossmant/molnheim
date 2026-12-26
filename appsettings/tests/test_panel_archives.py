import json
import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from appsettings.archive_test import trial
from appsettings.integrity import MANIFEST, checksums
from appsettings.models import PanelBackup
from appsettings.panel_backup import trouble
from computes.models import Compute
from operations.utils import words


class ArchiveTests(TestCase):
    def test_verify_remove_and_reject_links(self):
        self.client.force_login(get_user_model().objects.create_superuser("operator"))
        url = reverse("vmbackups:panel")
        with TemporaryDirectory() as tmp, self.settings(BASE_DIR=Path(tmp)):
            folder = Path(tmp) / "backups" / "molnheim-backup-20261222-224100"
            folder.mkdir(parents=True)
            data = folder / "data"
            data.write_text("test")
            (folder / MANIFEST).write_text(json.dumps(checksums(folder)))
            link = folder.with_name("molnheim-backup-20261222-224101")
            link.symlink_to(folder)
            page = self.client.get(url)
            self.assertContains(page, folder.name)
            self.assertNotContains(page, link.name)
            for unsafe in (link.name, "../" + folder.name):
                self.assertEqual(self.client.post(url, {"archive": unsafe, "action": "delete"}).status_code, 404)
            verify = {"archive": folder.name, "action": "verify"}
            self.assertContains(self.client.post(url, verify, follow=True), "It has no secret key.")
            data.write_text("changed")
            self.assertContains(self.client.post(url, verify, follow=True), "Its files are not as they were written.")
            self.client.post(url, {"archive": folder.name, "action": "delete"})
            self.assertFalse(folder.exists())

    @skipUnless(connection.vendor == "sqlite", "a copy of a SQLite database")
    def test_what_a_trial_finds(self):
        get_user_model().objects.create_superuser("operator")
        Compute.objects.create(name="kvm1", hostname="kvm1", login="root", bmc_password="secret", type=2)
        with TemporaryDirectory() as tmp:
            folder = Path(tmp) / "molnheim-backup-20261222-224100"
            (folder / "ssh").mkdir(parents=True)
            (folder / "ssh" / "id_ed25519").write_text("private")

            def made(key="the key", change=""):
                (folder / "db.sqlite3").unlink(missing_ok=True)
                with closing(sqlite3.connect(folder / "db.sqlite3")) as copy:
                    copy.executescript("\n".join(connection.connection.iterdump()))
                    if change:
                        copy.execute(change)
                        copy.commit()
                (folder / "secret_key").write_text(key + "\n")
                (folder / MANIFEST).write_text(json.dumps(checksums(folder)))
                return trial(folder)

            from django.conf import settings
            fine = made(settings.SECRET_KEY)
            self.assertEqual((fine["wrong"], fine["hosts"], fine["users"]), ([], 1, get_user_model().objects.count()))
            self.assertIn("cannot be read with its key", words(made("another")["wrong"]))
            with self.settings(PASSWORD_KEY=settings.SECRET_KEY):
                other = made("another")
                self.assertEqual(other["wrong"], [])
                self.assertIn("MOLNHEIM_PASSWORD_KEY", words(other["notes"]))
            self.assertIn("newer version", words(made(settings.SECRET_KEY, "INSERT INTO django_migrations (app, name, applied) VALUES ('computes', '9999_later', '2030-01-01')")["wrong"]))
            self.assertIn("no user", words(made(settings.SECRET_KEY, "DELETE FROM auth_user")["wrong"]))
            made(settings.SECRET_KEY)
            (folder / "db.sqlite3").write_bytes(b"x" * 5000)
            self.assertIn("not as they were written", words(trial(folder)["wrong"]))
            (folder / MANIFEST).write_text(json.dumps(checksums(folder)))
            self.assertIn("cannot be read", words(trial(folder)["wrong"]))

    def test_what_health_says(self):
        row = PanelBackup.objects.get_or_create(pk=1)[0]
        with patch("appsettings.panel_backup.installation", return_value={"backup": timezone.now()}):
            self.assertEqual(trouble(), [])
            PanelBackup.objects.update(tested={"name": "one", "at": 1, "wrong": [{"text": "Its database is damaged.", "values": {}}]})
            self.assertEqual(words(trouble()), "Its database is damaged.")
            self.client.force_login(get_user_model().objects.create_superuser("operator"))
            self.assertContains(self.client.get(reverse("attention")), "Its database is damaged.")
        PanelBackup.objects.update(tested={})
        with patch("appsettings.panel_backup.installation", return_value={"backup": timezone.now() - timedelta(days=3)}):
            self.assertIn("two days", words(trouble()))
            PanelBackup.objects.filter(pk=row.pk).update(enabled=False)
            self.assertEqual(trouble(), [])
