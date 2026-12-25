"""Recovery codes, and turning two-factor sign-in on and off on one's own."""
import re
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django_otp.plugins.otp_totp.models import TOTPDevice

from accounts import otp


def codes_on(page):
    return re.findall(r"\b[a-z0-9]{5}-[a-z0-9]{5}\b", re.search(r"<pre.*?</pre>", page.content.decode(), re.S)[0])


@override_settings(OTP_ENABLED=True)
class RecoveryTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("rec", password="pw-of-rec-1")
        self.client.force_login(self.user)

    def enroll(self):
        self.assertContains(self.client.get(reverse("accounts:otp_enroll")), "otpauth://totp/")
        with patch.object(TOTPDevice, "verify_token", return_value=True):
            page = self.client.post(reverse("accounts:otp_enroll"), {"code": "123 456"})
        return codes_on(page)

    def test_a_code_signs_in_once(self):
        codes = self.enroll()
        self.assertEqual(len(set(codes)), 10)
        for tries, signed_in in ((codes[0], True), (codes[0], False), (codes[1].upper().replace("-", ""), True), ("aaaaa-aaaaa", False)):
            self.client.logout()
            self.client.post(reverse("accounts:login"), {"username": "rec", "password": "pw-of-rec-1"})
            self.client.post(reverse("accounts:sign_in_code"), {"otp_token": tries})
            self.assertEqual("_auth_user_id" in self.client.session, signed_in, tries)
        self.assertEqual(self.user.recovery_codes.count(), 8)

    def test_turning_it_off_takes_a_code(self):
        codes = self.enroll()
        self.assertContains(self.client.get(reverse("accounts:profile")), "10 recovery codes left")
        self.client.post(reverse("accounts:otp_change"), {"action": "off", "code": "aaaaa-aaaaa"})
        self.assertTrue(otp.confirmed_devices(self.user).exists())
        page = self.client.post(reverse("accounts:otp_change"), {"action": "codes", "code": codes[3]})
        self.assertNotContains(page, codes[4])
        self.client.post(reverse("accounts:otp_change"), {"action": "off", "code": codes[4]})
        self.assertTrue(otp.confirmed_devices(self.user).exists())
        self.client.post(reverse("accounts:otp_change"), {"action": "off", "code": codes_on(page)[0]})
        self.assertFalse(otp.confirmed_devices(self.user).exists() or self.user.recovery_codes.exists())
