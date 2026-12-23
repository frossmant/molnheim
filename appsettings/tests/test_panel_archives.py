import json
from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from appsettings.integrity import MANIFEST, checksums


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
            self.assertContains(self.client.post(url, verify, follow=True), "Backup verified")
            data.write_text("changed")
            self.assertContains(self.client.post(url, verify, follow=True), "checksum mismatch")
            self.client.post(url, {"archive": folder.name, "action": "delete"})
            self.assertFalse(folder.exists())
