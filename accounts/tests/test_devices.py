from datetime import timedelta

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice
from rest_framework.test import APIClient

from accounts.models import ApiToken, DeviceGrant, UserAttributes
from logs.models import Logs


class DeviceTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("pairuser", password="old password")
        self.client.force_login(self.user)
        self.app = APIClient()
        self.start = "/api/v1/auth/device/"
        self.me = "/api/v1/auth/me/"

    def begin(self):
        response = self.app.post(self.start, {"name": "My phone"}, format="json", secure=True)
        self.assertEqual(response.status_code, 201)
        self.assertIn("no-store", response["Cache-Control"])
        self.codes = response.json()
        self.assertEqual(self.codes["verification_uri"], "https://testserver/accounts/pair/")

    def exchange(self):
        return self.app.post(self.start + "token/", {"device_code": self.codes["device_code"]}, format="json", secure=True)

    def decide(self, decision):
        return self.client.post("/accounts/pair/", {"code": self.codes["user_code"], "decision": decision}, secure=True)

    def test_pair_once_and_revoke(self):
        self.begin()
        self.assertEqual(self.exchange().status_code, 202)
        self.assertContains(self.decide("review"), "My phone")
        self.assertEqual(self.exchange().status_code, 202)
        self.assertContains(self.decide("approve"), "Approved")
        result = self.exchange()
        self.assertEqual(result.status_code, 200)
        self.assertIn("no-store", result["Cache-Control"])
        self.assertEqual(self.exchange().status_code, 400)
        token = result.json()["token"]
        self.assertNotIn(token, str(ApiToken.objects.values()))
        self.assertNotIn(token, str(Logs.objects.values()))
        self.app.credentials(HTTP_AUTHORIZATION="Token " + token)
        self.assertEqual(self.app.get(self.me).status_code, 401)
        self.assertEqual(self.app.get(self.me, secure=True).json()["username"], "pairuser")
        self.assertEqual(self.app.delete(self.me, secure=True).status_code, 204)
        self.assertEqual(self.app.get(self.me, secure=True).status_code, 401)

    def test_reject_http_expiry_deny_and_password_change(self):
        self.assertEqual(self.app.post(self.start, {"name": "phone"}, format="json").status_code, 403)
        self.begin()
        self.decide("deny")
        self.assertEqual(self.exchange().status_code, 400)
        self.begin()
        DeviceGrant.objects.update(expires=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.exchange().status_code, 400)
        self.begin()
        self.decide("approve")
        self.user.set_password("new password")
        self.user.save()
        self.assertEqual(self.exchange().status_code, 403)
        self.assertFalse(ApiToken.objects.exists())

    def test_must_change(self):
        self.begin()
        self.decide("approve")
        UserAttributes.objects.update_or_create(user=self.user, defaults={"must_change_password": True})
        self.assertEqual(self.exchange().status_code, 403)

    def test_browser_session_required(self):
        self.begin()
        self.assertEqual(self.app.post("/accounts/pair/", {"code": self.codes["user_code"]}, secure=True).status_code, 302)
        csrf = APIClient(enforce_csrf_checks=True)
        csrf.force_login(self.user)
        self.assertEqual(csrf.post("/accounts/pair/", {"decision": "approve", "code": self.codes["user_code"]},
                                  secure=True).status_code, 403)
        with self.settings(OTP_ENABLED=True):
            TOTPDevice.objects.create(user=self.user, confirmed=True)
            self.assertEqual(self.decide("approve").status_code, 403)
        self.assertEqual(self.exchange().status_code, 202)

    def native(self, secure=True, **extra):
        data = {"username": self.user.username, "password": "old password", "name": "Phone", **extra}
        return self.app.post("/api/v1/auth/login/", data, format="json", secure=secure)

    def test_native_login(self):
        self.assertEqual(self.native(secure=False).status_code, 403)
        self.assertEqual(self.native(password="wrong").status_code, 401)
        result = self.native()
        self.assertEqual(result.status_code, 200)
        self.assertIn("no-store", result["Cache-Control"])
        self.assertNotIn("sessionid", result.cookies)
        self.assertEqual(self.native().status_code, 409)
        self.app.credentials(HTTP_AUTHORIZATION="Token " + result.json()["token"])
        self.assertEqual(self.app.get(self.me, secure=True).json()["id"], self.user.pk)
        self.assertEqual(self.app.delete(self.me, secure=True).status_code, 204)

    def test_native_restrictions(self):
        with self.settings(OTP_ENABLED=True):
            TOTPDevice.objects.create(user=self.user, confirmed=True)
            self.assertEqual(self.native().status_code, 401)
            TOTPDevice.objects.all().delete()
        UserAttributes.objects.update_or_create(user=self.user, defaults={"must_change_password": True})
        self.assertEqual(self.native().status_code, 403)
        self.assertFalse(ApiToken.objects.filter(user=self.user).exists())

    def test_native_otp(self):
        from django_otp.oath import totp
        with self.settings(OTP_ENABLED=True):
            device = TOTPDevice.objects.create(user=self.user, confirmed=True)
            code = str(totp(device.bin_key)).zfill(device.digits)
            self.assertEqual(self.native(otp_token=code).status_code, 200)
            self.assertEqual(self.native(otp_token=code, name="Other").status_code, 401)

    def test_native_lockout(self):
        from appsettings.models import AppSettings
        AppSettings.objects.filter(key="LOGIN_FAILURE_LIMIT").update(value="3")
        for _ in range(3):
            self.native(password="wrong")
        self.assertEqual(self.native().status_code, 429)
        self.assertFalse(ApiToken.objects.filter(user=self.user).exists())
