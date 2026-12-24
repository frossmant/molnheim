from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from computes.diagnostics import system_info
from computes.from_env import sync_host
from computes.models import Compute


class DiagnosticsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser("diagnostics", password="test")
        self.client.force_login(self.user)
        self.host = Compute.objects.create(type=2, hostname="192.0.2.1", name="lab", login="root", host_uuid="original")

    @patch("computes.models.wvmHostDetails")
    def test_test_does_not_save(self, details):
        details.return_value.host_uuid.return_value = "new"
        response = self.client.post(reverse("add_host"), {"type": 2, "name": "new", "hostname": "192.0.2.2",
                                                              "login": "root", "test_ssh": "1"})
        self.assertContains(response, "No changes were saved")
        self.assertEqual(Compute.objects.count(), 1)

    @patch("computes.models.wvmHostDetails")
    def test_sync_checks_identity(self, details):
        details.return_value.host_uuid.return_value = "another"
        with self.assertRaises(ValidationError):
            sync_host(self.host, "192.0.2.2", "admin")
        self.host.refresh_from_db()
        self.assertEqual(self.host.hostname, "192.0.2.1")
        details.return_value.host_uuid.return_value = "original"
        sync_host(self.host, "192.0.2.2", "admin")
        self.host.refresh_from_db()
        self.assertEqual(self.host.hostname, "192.0.2.2")

    @patch("computes.diagnostics.subprocess.run")
    def test_linux_info(self, run):
        run.return_value.returncode = 0
        run.return_value.stdout = "6.8.1\n123.2 42.8\neth0 UP 192.0.2.1/24"
        result = system_info(self.host)
        self.assertIn("eth0", result["interfaces"])
        self.assertEqual(result["uptime"].seconds, 123)

    def test_the_pages_of_a_host_open_beside_it(self):
        away = patch("computes.models.connection_manager.get_connection", side_effect=RuntimeError("permission denied"))
        beside = {"HTTP_REFERER": f"http://testserver{reverse('bulk_migrate', args=[self.host.pk])}?maintenance=on&panel=1"}
        with away:
            page = self.client.get(reverse("overview", args=[self.host.pk]))
            for name in ("compute_diagnostics", "compute_delete"):
                self.assertContains(page, f'href="{reverse(name, args=[self.host.pk])}" data-own-panel=')
            page = self.client.get(reverse("compute_diagnostics", args=[self.host.pk]), {"panel": "1"})
            self.assertContains(page, f'data-panel-title="{self.host.name} · Diagnostics"')
            self.assertContains(page, '<span class="visually-hidden">')  # the panel shows it
            page = self.client.get(reverse("compute_delete", args=[self.host.pk]), {"panel": "1"})
            self.assertContains(page, f"Remove {self.host.name} from the panel?")
            # the form that only puts it in maintenance has no page of its own: the page beneath opens the host
            done = self.client.post(reverse("compute_maintenance", args=[self.host.pk]), {"maintenance": "on"}, **beside)
            self.assertTemplateUsed(done, "panel_done.html")
            self.assertEqual(done["X-Frame-Options"], "SAMEORIGIN")
            self.assertRedirects(self.client.post(reverse("compute_maintenance", args=[self.host.pk]), {"maintenance": "off"}),
                                 reverse("overview", args=[self.host.pk]), fetch_redirect_response=False)
        self.host.refresh_from_db()
        self.assertFalse(self.host.maintenance)

    def test_a_reason_several_hosts_have_is_told_once(self):
        from computes.views import said_once
        a, b, c = (Compute(pk=pk, name=name) for pk, name in enumerate("abc", 1))
        self.assertEqual(said_once({a: "Too old.", b: "Too old.", c: "Full"}), "a, b: Too old; c: Full")
        self.assertEqual(said_once({a: "Too old.", b: "Too old."}), "Too old.")

    def test_diagnostics_permissions_and_offline(self):
        url = reverse("compute_diagnostics", args=[self.host.pk])
        with patch("computes.models.connection_manager.get_connection", side_effect=RuntimeError("permission denied")):
            self.assertContains(self.client.get(url), "authorized key")
        self.user.is_superuser = False
        self.user.save()
        self.assertEqual(self.client.post(url).status_code, 403)
