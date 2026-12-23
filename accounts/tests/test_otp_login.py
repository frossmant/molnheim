# Modified for Molnheim.
"""OTP login (SingleDeviceOTPForm): a user with a confirmed TOTP device must
enter a valid code; a user without one logs in with the password alone. The
device is chosen by the server (a posted device id is ignored), so the single
token field of the login page works and no one else's device can be used."""

import time
from unittest.mock import patch

from axes.models import AccessAttempt
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django_otp.oath import totp
from django_otp.plugins.otp_totp.models import TOTPDevice

from accounts.otp import PENDING, SingleDeviceOTPForm
from appsettings.models import AppSettings
from logs.models import Logs


def token_for(device, offset=0):
    return format(
        totp(device.bin_key, step=device.step, t0=device.t0, digits=device.digits, drift=offset),
        "0{}d".format(device.digits),
    )


def wrong_token(device):
    """A code that is invalid now: it differs from the tokens of the current
    step and its neighbours (which TOTP accepts within its tolerance), so the
    test never flakes on a code that happens to match."""
    valid = {token_for(device, d) for d in (-1, 0, 1)}
    return next("%06d" % i for i in range(1000000) if "%06d" % i not in valid)


class SingleDeviceOTPFormTestCase(TestCase):
    def setUp(self):
        self.User = get_user_model()
        self.user = self.User.objects.create_user("alice", password="pw-correct-horse")

    def _form(self, **extra):
        data = {"username": "alice", "password": "pw-correct-horse", **extra}
        return SingleDeviceOTPForm(RequestFactory().post("/accounts/login/"), data=data)

    def _device(self, user=None, confirmed=True):
        return TOTPDevice.objects.create(user=user or self.user, confirmed=confirmed)

    def test_user_without_device_logs_in_with_password_only(self):
        self.assertTrue(self._form(otp_token="").is_valid())

    def test_user_with_device_needs_a_token(self):
        self._device()
        form = self._form(otp_token="")
        self.assertFalse(form.is_valid())

    def test_user_with_device_valid_token(self):
        device = self._device()
        self.assertTrue(self._form(otp_token=token_for(device)).is_valid())

    def test_user_with_device_invalid_token(self):
        device = self._device()
        self.assertFalse(self._form(otp_token=wrong_token(device)).is_valid())

    def test_single_token_field_without_device_id(self):
        # the login page posts only otp_token; the form must still find the device
        device = self._device()
        form = self._form(otp_token=token_for(device))
        self.assertTrue(form.is_valid(), form.errors)

    def test_an_unconfirmed_device_does_not_require_otp(self):
        self._device(confirmed=False)
        self.assertTrue(self._form(otp_token="").is_valid())

    def test_another_users_device_is_not_used(self):
        other = self.User.objects.create_user("mallory", password="x")
        other_device = self._device(user=other)
        # alice has no device of her own: a token from mallory's device is ignored
        self.assertTrue(self._form(otp_token=token_for(other_device)).is_valid())

    def test_a_posted_device_id_is_ignored(self):
        other = self.User.objects.create_user("mallory", password="x")
        alice_device = self._device()
        other_device = self._device(user=other)
        form = self._form(otp_token=token_for(alice_device), otp_device=other_device.persistent_id)
        self.assertTrue(form.is_valid(), form.errors)

    def test_token_cannot_be_replayed(self):
        device = self._device()
        code = token_for(device)
        self.assertTrue(self._form(otp_token=code).is_valid())
        self.assertFalse(self._form(otp_token=code).is_valid())


@override_settings(OTP_ENABLED=True)
class SignInTests(TestCase):
    """The login page asks for the password; a user with a device gives the code on the next page."""

    def setUp(self):
        self.user = get_user_model().objects.create_user("bob", password="pw-correct-horse")
        self.login, self.code = reverse("accounts:login"), reverse("accounts:sign_in_code")

    def password(self, password="pw-correct-horse", url=None):
        return self.client.post(url or self.login, {"username": "bob", "password": password})

    def device(self):
        return TOTPDevice.objects.create(user=self.user, confirmed=True)

    def enter(self, code):
        return self.client.post(self.code, {"otp_token": code})

    def signed_in(self):
        return "_auth_user_id" in self.client.session

    def messages(self):
        return list(Logs.objects.order_by("id").values_list("message", flat=True))

    def test_the_login_page_asks_for_no_code(self):
        self.assertNotContains(self.client.get(self.login), "otp_token")
        self.assertRedirects(self.client.get(self.code), self.login)

    def test_a_user_without_a_device_is_signed_in_by_the_password(self):
        TOTPDevice.objects.create(user=self.user, confirmed=False)
        self.assertRedirects(self.password(), "/", fetch_redirect_response=False)
        self.assertTrue(self.signed_in())

    def test_a_user_with_a_device_gives_the_code_next(self):
        device = self.device()
        response = self.password(url=self.login + "?next=/computes/")
        self.assertRedirects(response, self.code)
        self.assertFalse(self.signed_in())
        self.assertContains(self.client.get(self.code), "bob")
        code = token_for(device)
        self.assertRedirects(self.enter(code[:3] + " " + code[3:]), "/computes/", fetch_redirect_response=False)
        self.assertTrue(self.signed_in())
        self.assertNotIn(PENDING, self.client.session)
        self.assertEqual(self.messages(), ["Login"])

    def test_the_destination_is_the_panel_s_own(self):
        device = self.device()
        self.password(url=self.login + "?next=https://example.com/")
        self.assertRedirects(self.enter(token_for(device)), "/", fetch_redirect_response=False)

    def test_the_password_alone_opens_nothing(self):
        self.device()
        self.password()
        self.assertEqual(self.client.get(reverse("instances:index")).status_code, 302)

    def test_a_wrong_password_leads_to_no_code_page(self):
        self.device()
        self.assertEqual(self.password("wrong").status_code, 200)
        self.assertRedirects(self.client.get(self.code), self.login)

    def test_a_wrong_code_is_a_failed_login(self):
        device = self.device()
        self.password()
        self.assertContains(self.enter(wrong_token(device)), "Invalid token")
        self.assertFalse(self.signed_in())
        self.assertEqual(self.messages(), ["Login failed"])
        self.assertEqual(AccessAttempt.objects.get(username="bob").failures_since_start, 1)

    def test_wrong_codes_reach_the_lockout_which_holds_on_both_pages(self):
        AppSettings.objects.filter(key="LOGIN_FAILURE_LIMIT").update(value="2")
        device = self.device()
        self.password()
        self.enter(wrong_token(device))
        self.assertEqual(self.enter(wrong_token(device)).status_code, 429)
        TOTPDevice.objects.update(throttling_failure_count=0, throttling_failure_timestamp=None)
        self.assertEqual(self.enter(token_for(device)).status_code, 429)
        self.assertFalse(self.signed_in())
        self.assertEqual(self.password().status_code, 429)

    def test_a_right_password_does_not_clear_the_wrong_codes(self):
        AppSettings.objects.filter(key="LOGIN_FAILURE_LIMIT").update(value="2")
        device = self.device()
        for answer in (200, 429):
            self.password()
            self.assertEqual(self.enter(wrong_token(device)).status_code, answer)

    def test_the_password_holds_for_a_while_and_only_while_it_is_the_password(self):
        device = self.device()
        self.password()
        with patch("accounts.otp.time.time", return_value=time.time() + 601):
            self.assertRedirects(self.enter(token_for(device)), self.login, fetch_redirect_response=False)
        self.password()
        self.user.set_password("another-one")
        self.user.save()
        self.assertRedirects(self.enter(token_for(device)), self.login)
        self.user.set_password("pw-correct-horse")
        self.user.save()
        self.password()
        get_user_model().objects.update(is_active=False)
        self.assertRedirects(self.enter(token_for(device)), self.login)
        self.assertFalse(self.signed_in())

    def test_an_oversized_username_is_refused_by_the_form(self):
        response = self.client.post(self.login, {"username": "x" * 300, "password": "pw"})
        self.assertIn("username", response.context["form"].errors)
        self.assertEqual(self.messages(), [])

    def test_a_signed_in_user_is_sent_on(self):
        self.client.force_login(self.user)
        self.assertRedirects(self.client.get(self.login + "?next=/computes/"), "/computes/", fetch_redirect_response=False)
        self.assertRedirects(self.client.get(self.code), "/", fetch_redirect_response=False)

    @override_settings(OTP_ENABLED=False)
    def test_without_otp_the_password_is_all(self):
        self.device()
        self.password()
        self.assertTrue(self.signed_in())
        self.assertEqual(self.client_class().get(self.code).status_code, 404)
