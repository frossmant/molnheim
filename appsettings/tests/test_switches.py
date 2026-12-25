"""The switches in Administration, Settings: what they turn on and off, and those the server's configuration sets."""
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.gate import barred
from appsettings.models import AppSettings
from appsettings.settings import app_settings, get_settings, switched_on


class SwitchTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("sw_admin", "a@example.com", "x")
        self.user = get_user_model().objects.create_user("sw_user", password="x")
        self.client.force_login(self.admin)
        self.addCleanup(lambda: [delattr(app_settings, key) for key in ("TWO_FACTOR", "TWO_FACTOR_REQUIRED", "PASSKEYS", "BROWSER_NOTIFICATIONS", "SERIAL_CONSOLE") if hasattr(app_settings, key)])

    def save(self, section, **values):
        self.client.post(reverse("appsettings") + f"?section={section}", values)
        get_settings()

    def test_what_is_off_is_not_shown(self):
        profile = self.client.get(reverse("accounts:profile"))
        for part in ('id="two-factor"', 'id="passkeys"', 'id="web-push"'):
            self.assertContains(profile, part)
        self.assertFalse(switched_on("SERIAL_CONSOLE"))
        self.save("login", TWO_FACTOR="False", PASSKEYS="False")
        self.save("general", BROWSER_NOTIFICATIONS="False")
        self.save("console", SERIAL_CONSOLE="True")
        profile = self.client.get(reverse("accounts:profile"))
        for part in ('id="two-factor"', 'id="passkeys"', 'id="web-push"'):
            self.assertNotContains(profile, part)
        self.assertTrue(switched_on("SERIAL_CONSOLE"))
        self.assertEqual(self.client.post(reverse("push_sign_up"), "{}", content_type="application/json").status_code, 404)
        self.assertEqual(self.client.post(reverse("accounts:passkey_options")).status_code, 404)
        self.assertEqual(self.client.get(reverse("accounts:otp_enroll")).status_code, 404)

    def test_who_must_set_up_two_factor(self):
        self.save("login", TWO_FACTOR_REQUIRED="administrators")
        self.assertEqual((barred(self.admin), barred(self.user)), ("otp", None))
        self.assertRedirects(self.client.get(reverse("index")), reverse("accounts:otp_enroll"))
        AppSettings.objects.filter(key="TWO_FACTOR_REQUIRED").update(value="everyone")
        get_settings()
        self.assertEqual(barred(self.user), "otp")
        AppSettings.objects.filter(key="TWO_FACTOR").update(value="False")
        get_settings()
        self.assertIsNone(barred(self.admin))

    @override_settings(OTP_ENABLED=False, SERIAL_CONSOLE_ENABLED=True)
    def test_the_servers_configuration_goes_first(self):
        self.save("login", TWO_FACTOR="False")
        self.assertEqual(AppSettings.objects.get(key="TWO_FACTOR").value, "True")
        self.assertEqual((switched_on("TWO_FACTOR"), switched_on("SERIAL_CONSOLE")), (False, True))
        page = self.client.get(reverse("appsettings") + "?section=login")
        self.assertContains(page, "configuration sets this", count=1)
        self.assertNotContains(page, 'type="hidden" name="TWO_FACTOR"')
