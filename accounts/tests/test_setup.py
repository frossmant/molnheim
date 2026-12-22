import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth.models import User
from django.core.exceptions import ImproperlyConfigured
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from accounts.apps import create_admin
from computes.models import Compute
from molnheim.environment import apply_aliases


class EnvironmentTests(SimpleTestCase):
    def test_aliases_and_legacy_settings(self):
        env = {"MOLNHEIM_HTTPS": "true", "MOLNHEIM_LDAP_ENABLED": "false", "MOLNHEIM_TIMEZONE": "Europe/Stockholm",
               "MOLNHEIM_EMAIL_USE_TLS": "1", "WEBVIRTCLOUD_DB_HOST": "db", "MOLNHEIM_COMPUTES": "vm=host"}
        apply_aliases(env)
        self.assertEqual(env["WEBVIRTCLOUD_HTTPS"], "1")
        self.assertEqual(env["WEBVIRTCLOUD_LDAP"], "0")
        self.assertEqual(env["WEBVIRTCLOUD_DB_HOST"], "db")
        self.assertEqual(env["WEBVIRTCLOUD_COMPUTES"], "vm=host")
        self.assertEqual(env["TZ"], "Europe/Stockholm")
        self.assertEqual(env["EMAIL_USE_TLS"], "1")

    def test_invalid_configuration_stops_startup(self):
        for env in [{"MOLNHEIM_HTTPS": "maybe"}, {"MOLNHEIM_DATABASE": "postgresql"},
                    {"MOLNHEIM_DATABASE": "sqlite", "WEBVIRTCLOUD_DB_HOST": "db"}]:
            with self.subTest(env=env), self.assertRaises(ImproperlyConfigured):
                apply_aliases(env)


@override_settings(FIRST_RUN_SETUP=True)
class SetupTests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.token = self.base / "data/setup_token"
        self.url = reverse("accounts:login")
        User.objects.all().delete()
        base = override_settings(BASE_DIR=self.base)
        base.enable()
        self.addCleanup(base.disable)
        env = patch.dict(os.environ, {"ADMIN_USERNAME": "admin", "ADMIN_PASSWORD": ""})
        env.start()
        self.addCleanup(env.stop)
        create_admin(None, apps=apps, plan=[])
        self.data = {"token": self.token.read_text().strip(), "username": "operator",
                     "password1": "Moonset!1248-Lake", "password2": "Moonset!1248-Lake",
                     "hostname": "panel.example.org", "timezone": "UTC", "compute": "kvm.example.org"}

    def test_token_is_private_and_csrf_is_required(self):
        self.assertEqual(self.token.stat().st_mode & 0o777, 0o600)
        self.assertFalse(User.objects.get().is_active)
        self.assertNotContains(self.client.get(self.url), self.data["token"])
        self.assertEqual(Client(enforce_csrf_checks=True).post(self.url, self.data).status_code, 403)

    def test_invalid_token_and_invalid_settings_do_not_activate(self):
        for change in ({"token": "wrong"}, {"timezone": "bad"}, {"compute": "bad/host"}, {"password2": "bad"}):
            with self.subTest(change=change):
                answer = self.client.post(self.url, {**self.data, **change})
                self.assertContains(answer, 'id="setup-form"')
                self.assertNotContains(answer, self.data["token"])
                self.assertFalse(User.objects.get().is_active)
                self.assertFalse(Compute.objects.exists())

    def test_token_can_only_activate_once(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(self.url, self.data).status_code, 302)
        self.assertFalse(self.token.exists())
        self.assertTrue(User.objects.get(username="operator", is_active=True).check_password(self.data["password1"]))
        self.assertEqual(Compute.objects.get().hostname, "kvm.example.org")
        self.assertNotContains(self.client.get(self.url), 'id="setup-form"')
        create_admin(None, apps=apps, plan=[])
        self.assertFalse(self.token.exists())
