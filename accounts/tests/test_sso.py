import base64
import json
from time import time
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from django.contrib.auth.models import Group, User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from accounts import oidc
from accounts.gate import needs_otp
from accounts.models import ExternalIdentity, Passkey, Role
from django.core.exceptions import ImproperlyConfigured
from molnheim.oidc_env import oidc_settings

ENV = {"MOLNHEIM_OIDC_ENABLED": "1", "MOLNHEIM_OIDC_ISSUER": "https://idp.example.com", "MOLNHEIM_OIDC_CLIENT_ID": "panel",
       "MOLNHEIM_OIDC_CLIENT_SECRET": "s", "MOLNHEIM_OIDC_GROUP_ADMINS": "admins", "MOLNHEIM_OIDC_MIRROR_GROUPS": "1"}
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
FOUND = {"issuer": "https://idp.example.com", "authorization_endpoint": "https://idp.example.com/auth",
         "token_endpoint": "https://idp.example.com/token", "jwks_uri": "https://idp.example.com/keys"}


class SettingsTests(SimpleTestCase):
    def test_the_environment(self):
        self.assertEqual(oidc_settings({}), {})
        self.assertFalse(oidc_settings(ENV)["link_existing"])
        for wrong in ({"MOLNHEIM_OIDC_ISSUER": ""}, {"MOLNHEIM_OIDC_ISSUER": "http://idp"}, {"MOLNHEIM_OIDC_SCOPES": "email"},
                      {"MOLNHEIM_OIDC_CREATE_USERS": "maybe"}):
            with self.subTest(wrong=wrong), self.assertRaises(ImproperlyConfigured):
                oidc_settings({**ENV, **wrong})


@override_settings(OIDC=oidc_settings(ENV))
class SingleSignOnTests(TestCase):
    def setUp(self):
        keys = MagicMock()
        keys.get_signing_key_from_jwt.return_value.key = KEY.public_key()
        patcher = patch.object(oidc, "provider", return_value=(FOUND, keys))
        patcher.start()
        self.addCleanup(patcher.stop)

    def sign_in(self, start="accounts:oidc_start", key=KEY, algorithm="RS256", **claims):
        query = parse_qs(urlsplit(self.client.get(reverse(start) + "?next=/jobs/").url).query)
        self.assertEqual(query["code_challenge_method"], ["S256"])
        token = jwt.encode({"iss": FOUND["issuer"], "aud": "panel", "sub": "1", "iat": time(), "exp": time() + 60, "nonce": query["nonce"][0],
                            "preferred_username": "anna", "email": "anna@example.com", "groups": [], **claims}, key, algorithm=algorithm)
        with patch.object(oidc.requests, "post") as post:
            post.return_value.json.return_value = {"id_token": token}
            answer = self.client.get(reverse("accounts:oidc_callback"), {"code": "c", "state": query["state"][0]})
        return answer

    def signed_in(self):
        return self.client.session.get("_auth_user_id")

    def test_the_first_sign_in_makes_an_account_and_the_groups_are_followed(self):
        ops = Group.objects.create(name="ops")
        answer = self.sign_in(groups=["admins", "ops", "unknown"], given_name="Anna")
        self.assertRedirects(answer, "/jobs/", fetch_redirect_response=False)
        user = User.objects.get(username="anna")
        self.assertEqual((user.is_superuser, user.first_name, user.email, list(user.groups.all())), (True, "Anna", "anna@example.com", [ops]))
        self.assertFalse(user.has_usable_password())
        self.client.logout()
        self.sign_in(preferred_username="anna2")  # known by its subject; no longer an administrator
        user.refresh_from_db()
        self.assertEqual((User.objects.filter(username="anna2").exists(), user.is_superuser, user.groups.count()), (False, False, 0))
        self.assertEqual(self.signed_in(), str(user.pk))
        User.objects.filter(pk=user.pk).update(is_active=False)
        self.client.logout()
        self.sign_in()
        self.assertIsNone(self.signed_in())

    def test_a_name_the_panel_has_is_not_taken_over(self):
        user = User.objects.create_user("anna", password="pw")
        self.sign_in()
        self.assertIsNone(self.signed_in())
        self.assertFalse(ExternalIdentity.objects.exists())
        self.client.force_login(user)
        self.sign_in("accounts:oidc_link", groups=["admins"])
        self.assertEqual(ExternalIdentity.objects.get().user, user)
        self.client.logout()
        self.sign_in(groups=["admins"])
        self.assertEqual(self.signed_in(), str(user.pk))
        user.refresh_from_db()
        self.assertFalse(user.is_superuser)  # an account with a password is the panel's
        self.client.post(reverse("accounts:oidc_unlink"))
        self.assertFalse(ExternalIdentity.objects.exists())

    def test_tokens_that_are_not_the_panels_are_refused(self):
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        for wrong in ({"aud": "other"}, {"iss": "https://evil.example.com"}, {"exp": time() - 600}, {"nonce": "x"}, {"key": other},
                      {"aud": ["panel", "other"]}, {"key": "secret" * 8, "algorithm": "HS256"}):
            with self.subTest(wrong=wrong), self.assertLogs("accounts.oidc", "ERROR"):
                self.assertRedirects(self.sign_in(**wrong), reverse("accounts:login"), fetch_redirect_response=False)
                self.assertIsNone(self.signed_in())
        self.assertFalse(User.objects.filter(username="anna").exists())

    def test_the_state_is_checked_and_used_once(self):
        self.client.get(reverse("accounts:oidc_start"))
        self.client.get(reverse("accounts:oidc_callback"), {"code": "c", "state": "x"})
        self.assertIsNone(self.signed_in())
        self.assertNotIn("oidc", self.client.session)

    def test_access_groups_and_no_new_accounts(self):
        with override_settings(OIDC=oidc_settings({**ENV, "MOLNHEIM_OIDC_GROUP_ACCESS": "panel"})):
            self.sign_in(groups=["x"])
            self.assertIsNone(self.signed_in())
            self.sign_in(groups=["panel"])
            self.assertIsNotNone(self.signed_in())
        self.client.logout()
        with override_settings(OIDC=oidc_settings({**ENV, "MOLNHEIM_OIDC_CREATE_USERS": "0"})):
            self.sign_in(sub="2", preferred_username="bo")
            self.assertIsNone(self.signed_in())

    @override_settings(OTP_ENABLED=True)
    def test_the_second_factor_of_a_role_is_the_providers(self):
        self.sign_in()
        user = User.objects.get(username="anna")
        group = Group.objects.create(name="g")
        user.groups.add(group)
        Role.objects.create(name="r", require_otp=True).groups.add(group)
        self.assertFalse(needs_otp(user))
        user.set_password("pw")
        self.assertTrue(needs_otp(user))

    def test_the_sign_in_page_offers_it(self):
        self.assertContains(self.client.get(reverse("accounts:login")), reverse("accounts:oidc_start"))
        with override_settings(OIDC={}):
            self.assertNotContains(self.client.get(reverse("accounts:login")), reverse("accounts:oidc_start"))
            self.assertEqual(self.client.get(reverse("accounts:oidc_start")).status_code, 404)


class PasskeyTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("keys", password="pw")

    def post(self, name, body=None):
        return self.client.post(reverse(name), json.dumps(body or {}), content_type="application/json", secure=True)

    def credential(self, origin):
        data = base64.urlsafe_b64encode(json.dumps({"origin": origin}).encode()).rstrip(b"=").decode()
        return {"id": "abc", "response": {"clientDataJSON": data}}

    def test_a_key_is_added_and_signs_in(self):
        self.client.force_login(self.user)
        self.assertEqual(self.post("accounts:passkey_options").json()["rp"]["id"], "testserver")
        done = MagicMock(credential_id=b"id", credential_public_key=b"key", sign_count=1)
        with patch("accounts.passkeys.webauthn.verify_registration_response", return_value=done) as verify:
            self.assertEqual(self.post("accounts:passkey_add", {"credential": self.credential("https://testserver:8443"), "name": "Laptop"}).status_code, 200)
            self.assertTrue(verify.call_args.kwargs["require_user_verification"])
            self.assertEqual(self.post("accounts:passkey_add", {"credential": self.credential("https://testserver")}).status_code, 400)  # used challenge
        key = Passkey.objects.get()
        self.assertContains(self.client.get(reverse("accounts:profile")), "Laptop")
        self.client.logout()
        Passkey.objects.update(credential="abc")
        checked = MagicMock(new_sign_count=2)
        with patch("accounts.passkeys.webauthn.verify_authentication_response", return_value=checked):
            for origin, status in (("https://evil.example.com", 400), ("http://testserver", 400), ("https://testserver", 200)):
                self.post("accounts:passkey_sign_in_options")
                answer = self.post("accounts:passkey_sign_in", {"credential": self.credential(origin), "next": "https://evil.example.com"})
                self.assertEqual(answer.status_code, status)
        self.assertEqual(answer.json(), {"next": "/"})
        self.assertEqual(self.client.session["_auth_user_id"], str(self.user.pk))
        key.refresh_from_db()
        self.assertEqual(key.sign_count, 2)

    def test_a_blocked_user_and_a_forged_answer_do_not_sign_in(self):
        Passkey.objects.create(user=self.user, name="k", credential="abc", public_key="a2V5")
        self.post("accounts:passkey_sign_in_options")
        self.assertEqual(self.post("accounts:passkey_sign_in", {"credential": self.credential("https://testserver")}).status_code, 400)
        User.objects.update(is_active=False)
        self.post("accounts:passkey_sign_in_options")
        with patch("accounts.passkeys.webauthn.verify_authentication_response"):
            self.assertEqual(self.post("accounts:passkey_sign_in", {"credential": self.credential("https://testserver")}).status_code, 403)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_only_their_owner_and_an_administrator_delete_them(self):
        key = Passkey.objects.create(user=self.user, name="k", credential="abc", public_key="a2V5")
        other = User.objects.create_user("other")
        self.client.force_login(other)
        self.assertEqual(self.client.post(reverse("accounts:passkey_delete", args=[key.pk])).status_code, 404)
        self.client.post(reverse("accounts:account_passkey_delete", args=[self.user.pk, key.pk]))
        self.assertTrue(Passkey.objects.exists())
        self.client.force_login(User.objects.create_superuser("root2"))
        self.client.post(reverse("accounts:account_passkey_delete", args=[self.user.pk, key.pk]))
        self.assertFalse(Passkey.objects.exists())
