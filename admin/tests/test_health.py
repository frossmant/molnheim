from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from instances.views import fleet_summary
from operations.models import Operation


class FleetTests(SimpleTestCase):
    def test_running_totals_ignore_offline_and_unknown(self):
        rows = [SimpleNamespace(info=row) for row in ([1, 0, 2048, 2], [5, 0, 1024, 1], None)]
        host = SimpleNamespace(status=True, ram_size=8 * 2**20)  # one that is down has no memory to give
        hosts = [host, SimpleNamespace(status=False, ram_size=None)]
        self.assertEqual(fleet_summary(SimpleNamespace(is_superuser=True), rows, hosts)["assigned"], 25)
        self.assertEqual(fleet_summary(SimpleNamespace(is_superuser=True), rows), {
            "running": 1, "unknown": 1, "sized": True, "cpus": 3, "memory": 3145728,
            "running_cpus": 2, "running_memory": 2097152, "room": 0, "assigned": None,
        })


class HealthTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("health-check", is_staff=True)
        self.client.force_login(self.user)
        self.url = reverse("admin:health")

    def test_staff_cannot_read_health_or_download(self):
        for suffix in ("", "?download=json"):
            self.assertEqual(self.client.get(self.url + suffix).status_code, 403)

    def test_admin_report_is_redacted(self):
        self.user.is_superuser = True
        self.user.save()
        Operation.objects.create(kind="sample", state=Operation.FAILED, finished_at=timezone.now(),
                                 resource_label="private-label", params={"secret": "private-key"})
        with patch("operations.models.last_seen", return_value=None):
            response = self.client.get(self.url)
            self.assertContains(response, "private-label")
            report = self.client.get(self.url + "?download=json")
        self.assertFalse(report.json()["worker_online"])
        self.assertEqual(report.json()["jobs"]["failed"], 1)
        self.assertNotContains(report, "private-")
        self.assertIn("no-store", report["Cache-Control"])


class InstallationTests(SimpleTestCase):
    def test_only_public_material_is_displayed(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from admin.installation import installation

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".ssh").mkdir()
            (root / ".ssh/id_ed25519").write_text("private")
            (root / ".ssh/id_ed25519.pub").write_text("ssh-ed25519 example comment")
            (root / "config/ca").mkdir(parents=True)
            (root / "config/ca/internal.crt").touch()
            self.assertEqual(installation(root, root), {"ssh": "ssh-ed25519 example", "ca": ["internal.crt"]})
