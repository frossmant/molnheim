"""The week ahead, and notifications in browsers."""
import json
from datetime import time
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import UserInstance
from computes.models import Compute
from instances.models import Instance, SnapshotPolicy
from operations import alerts, week, webpush
from operations.models import Delivery, NotifyTarget, PushDevice
from operations.utils import say


class WeekTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("week_admin", "a@example.com", "x")
        self.client.force_login(self.admin)
        self.vm = Instance.objects.create(name="app", compute=Compute.objects.create(name="kvm01", hostname="192.0.2.1", type=2), uuid="u")

    def test_two_that_meet_on_a_vm(self):
        for name, clock in (("first", time(2, 0)), ("second", time(2, 5)), ("third", time(9, 0))):
            policy = SnapshotPolicy.objects.create(name=name, time=clock, owner=self.admin)
            policy.instances.add(self.vm)
        page = self.client.get(reverse("operations:week"))
        self.assertEqual({row["title"] for row in page.context["clashes"]}, {"first", "second"})
        rows = page.context["days"][2]["rows"]
        self.assertEqual([(row["title"], row["width"]) for row in rows if row["kind"] == "snapshot"], [("first", 50.0), ("second", 50.0), ("third", 100.0)])

    def test_a_day_without_a_plan_is_empty(self):
        self.assertEqual(week.lanes([], timezone.localdate(), week.scale([])), [])


class SealTests(SimpleTestCase):
    def test_the_browser_reads_what_was_sealed_for_it(self):
        theirs, secret = ec.generate_private_key(webpush.CURVE), b"0123456789abcdef"
        body = webpush.sealed(b"hello", webpush._encode(webpush._point(theirs)), webpush._encode(secret))
        salt, ours = body[:16], body[21:86]
        shared = theirs.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(webpush.CURVE, ours))
        material = webpush._derive(shared, secret, b"WebPush: info\0" + webpush._point(theirs) + ours, 32)
        plain = AESGCM(webpush._derive(material, salt, b"Content-Encoding: aes128gcm\0", 16)).decrypt(webpush._derive(material, salt, b"Content-Encoding: nonce\0", 12), body[86:], None)
        self.assertEqual(plain, b"hello\x02")

    def test_only_the_push_services(self):
        for good in ("https://fcm.googleapis.com/fcm/send/x", "https://updates.push.services.mozilla.com/wpush/v2/x", "https://web.push.apple.com/x", "https://wns2-db5p.notify.windows.com/w/?token=x"):
            self.assertTrue(webpush.allowed(good), good)
        for bad in ("http://fcm.googleapis.com/x", "https://192.0.2.1/x", "https://fcm.googleapis.com.example.com/x", "https://user@fcm.googleapis.com/x", "https://fcm.googleapis.com:22/", "https://evilpush.apple.com/"):
            self.assertFalse(webpush.allowed(bad), bad)


@override_settings(SECRET_KEY="k")
class PushTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.admin, self.owner, self.other = users.create_superuser("push_admin", "a@example.com", "x"), users.create_user("push_owner"), users.create_user("push_other")
        self.vm = Instance.objects.create(name="app", compute=Compute.objects.create(name="kvm01", hostname="192.0.2.1", type=2), uuid="u")
        UserInstance.objects.create(user=self.owner, instance=self.vm)

    def sign_up(self, user, name, secure=True):
        self.client.force_login(user)
        key = webpush._encode(webpush._point(ec.generate_private_key(webpush.CURVE)))
        return self.client.post(reverse("push_sign_up"), json.dumps({"endpoint": f"https://fcm.googleapis.com/{name}", "keys": {"p256dh": key, "auth": webpush._encode(b"0" * 16)}}),
                                content_type="application/json", secure=secure, HTTP_USER_AGENT="Mozilla/5.0 (Macintosh; Mac OS X) Chrome/140 Safari/537")

    def test_who_is_told_of_what(self):
        self.assertEqual(self.sign_up(self.owner, "none", secure=False).status_code, 400)
        for user, name in ((self.other, "x"), (self.owner, "o"), (self.admin, "a")):
            self.assertEqual(self.sign_up(user, name).status_code, 200)
        target = NotifyTarget.objects.get()  # the administrator's first device made it
        self.assertEqual((target.kind, PushDevice.objects.first().name), ("browser", "Chrome · Mac"))
        alerts.alert(say("fault"), say("x"), event="vm.fault", vm=self.vm)
        alerts.alert(say("offline"), say("x"), event="host.offline", compute=self.vm.compute)
        sent = []

        def push(device, body, urgent=False):
            sent.append((device["endpoint"][-1], body["title"], urgent))
            if device["endpoint"].endswith("o"):
                raise webpush.Gone
        with patch("operations.webpush.push", side_effect=push):
            alerts.send()
        self.assertEqual(sorted(sent), [("a", "fault", True), ("a", "offline", True), ("o", "fault", True)])
        self.assertFalse(PushDevice.objects.filter(user=self.owner).exists())
        self.assertFalse(Delivery.objects.filter(sent_at=None).exists())

    def test_the_profile_and_the_worker(self):
        self.sign_up(self.admin, "a")
        page = self.client.get(reverse("accounts:profile"))
        self.assertContains(page, "Chrome · Mac")
        self.assertContains(page, webpush.public_key())
        self.client.logout()
        self.assertEqual(self.client.get("/sw.js")["Content-Type"], "text/javascript")
        self.assertEqual(self.client.get("/manifest.webmanifest").json()["start_url"], "/")

    def test_what_is_sent_is_signed(self):
        with patch("operations.webpush.urllib.request.build_opener") as opener:
            webpush.push({"endpoint": "https://fcm.googleapis.com/a", "p256dh": webpush.public_key(), "auth": webpush._encode(b"0" * 16), "origin": "https://panel.example.com"}, {"title": "x"})
        request = opener.return_value.open.call_args.args[0]
        self.assertTrue(request.headers["Authorization"].startswith("vapid t=ey"))
        import jwt
        token = request.headers["Authorization"][8:].split(",")[0]
        self.assertEqual(jwt.decode(token, webpush.key().public_key(), algorithms=["ES256"], audience="https://fcm.googleapis.com")["sub"], "https://panel.example.com")
