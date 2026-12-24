"""The patches VMs and hosts miss, read from SUSE Multi-Linux Manager or Uyuni."""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from computes.models import Compute
from instances import attention, rules
from instances.models import Instance
from operations.models import Alert, NotifyTarget
from operations.utils import words
from patches import reader
from patches.models import Advisory, PatchServer, PatchState

from .fake import FakeManager, erratum

WEB, DB = "11111111-0000-4000-8000-000000000001", "11111111-0000-4000-8000-000000000002"


class PatchTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.fake = FakeManager()
        cls.addClassCleanup(cls.fake.close)

    def setUp(self):
        self.host = Compute.objects.create(name="srv1", hostname="192.0.2.1", login="u", type=2)
        self.web = Instance.objects.create(compute=self.host, name="web", uuid=WEB)
        self.db = Instance.objects.create(compute=self.host, name="db", uuid=DB)
        self.server = PatchServer.objects.create(url=self.fake.url, username="api", password="secret", ca=self.fake.ca)
        fake = self.fake
        fake.asked, fake.refused, fake.moved, fake.reboot = [], set(), False, [1]
        fake.cves = {"SUSE-1": ["CVE-2026-2", "CVE-2026-1"]}
        fake.systems = {
            1: {"name": "web.example.com", "uuid": WEB.replace("-", ""), "packages": [{}, {}],  # the server knows UUIDs without dashes
                "errata": [erratum("FIX-1", "Bug Fix Advisory"), erratum("SUSE-1", date="2026-12-02", reboot=True)]},
            2: {"name": "DB.example.com", "errata": []},  # not known as a guest there: by its name
            3: {"name": "srv1", "errata": [erratum("SUSE-1")]},
            4: {"name": "laptop"},
        }
        self.root = User.objects.create_superuser("boss")
        self.client.force_login(self.root)

    def read(self):
        PatchServer.objects.update(error="")
        ended = reader.read(self.server)
        self.server.refresh_from_db()
        return ended

    def state(self, one):
        return PatchState.objects.get(**{"compute" if isinstance(one, Compute) else "instance": one})

    def test_systems_are_found_by_uuid_or_name_with_what_they_miss(self):
        self.assertTrue(self.read(), self.server.error)
        web = self.state(self.web)
        self.assertEqual((web.security, web.other, web.packages, web.reboot), (1, 1, 2, True))
        self.assertEqual([patch["name"] for patch in web.patches], ["SUSE-1", "FIX-1"])  # security first
        self.assertEqual((self.state(self.db).total, self.state(self.host).security), (0, 1))
        self.assertEqual(PatchState.objects.get(name="laptop").host, None)
        self.assertEqual(Advisory.objects.get().cves, ["CVE-2026-1", "CVE-2026-2"])
        methods = [method for method, _args in self.fake.asked]
        self.assertEqual(methods.count("errata/listCves"), 1)
        self.assertNotIn(("system/getRelevantErrata", {"sid": "4"}), self.fake.asked)  # one the panel does not have is not looked into
        # only the sign-in and the sign-out are posted
        self.assertEqual([m for m in methods if m.startswith("/")], ["/rhn/manager/api/auth/login", "/rhn/manager/api/auth/logout"])

    def test_a_guest_the_panel_does_not_have_is_not_guessed_by_its_name(self):
        self.fake.systems = {1: {"name": "web", "uuid": "99999999-0000-4000-8000-000000000009"}}
        self.read()
        self.assertIsNone(PatchState.objects.get().host)

    def test_a_machine_registered_twice_is_the_entry_that_reports(self):
        self.fake.systems[9] = {"name": "web-old", "uuid": WEB, "last_checkin": "2025-01-01T00:00:00Z"}
        self.read()
        self.assertEqual(self.state(self.web).system, 1)
        self.fake.systems[9]["last_checkin"] = "2026-12-25T00:00:00Z"  # registered again
        self.read()
        self.assertEqual(self.state(self.web).system, 9)
        del self.fake.systems[1]
        self.read()
        self.assertFalse(PatchState.objects.filter(system=1).exists())

    def test_what_goes_wrong_is_said_and_what_was_read_stays(self):
        self.read()
        cases = [({"password": "wrong"}, "refused the user name or password"), ({"ca": ""}, "certificate is not trusted"),
                 ({"url": "https://127.0.0.1:1"}, "refused")]
        for change, text in cases:
            with self.subTest(text):
                server = PatchServer(**{"pk": self.server.pk, "url": self.fake.url, "username": "api", "password": "secret", "ca": self.fake.ca, **change})
                self.assertFalse(reader.read(server))
                self.server.refresh_from_db()
                self.assertIn(text, self.server.error)
                self.assertNotIn("wrong", self.server.error)
        self.assertEqual(self.state(self.web).security, 1)
        self.fake.moved = True  # the password follows no redirect
        self.assertFalse(self.read())
        self.assertIn("302", self.server.error)

    def test_a_system_the_user_may_not_see_leaves_the_others(self):
        self.read()
        self.fake.refused = {1}
        self.assertTrue(self.read())
        self.assertEqual((self.server.unread, self.state(self.web).security), (1, 1))

    def test_new_security_patches_are_told_once(self):
        NotifyTarget.objects.create(name="chat", kind="webhook", events=["vm.patches", "host.patches"], config={})
        self.read()
        self.assertFalse(Alert.objects.exists())  # not of all there is at first
        self.fake.systems[1]["errata"].append(erratum("SUSE-2"))
        self.read()
        self.read()
        alert = Alert.objects.get()
        self.assertEqual((alert.event, alert.vm, words(alert.subject), words(alert.text)), ("vm.patches", "web", "web: new security patches missing (1)", "SUSE-2"))
        self.fake.systems[1]["errata"] = []
        self.read()
        self.assertTrue(Alert.objects.order_by("-pk").first().resolved)

    def test_when_it_is_read(self):
        now = timezone.now()
        self.assertTrue(reader.due(self.server, now))
        self.server.tried_at = now - timedelta(hours=1)
        self.assertFalse(reader.due(self.server, now))
        self.server.error = "down"
        self.assertTrue(reader.due(self.server, now))
        self.server.error, self.server.asked = "", True
        self.assertTrue(reader.due(self.server, now))
        self.server.enabled = False
        self.assertFalse(reader.due(self.server, now))
        self.assertFalse(reader.due(None, now))

    def test_needs_attention_until_another_patch_is_missing(self):
        self.read()
        page = self.client.get(reverse("attention"))
        self.assertContains(page, 'data-item="patches"', count=2)  # the VM and the host
        self.assertContains(page, "1 security patch missing")
        self.assertContains(page, "Waits for a restart")
        self.client.post(reverse("patches:acknowledge", args=[self.state(self.web).pk]))
        self.assertEqual([row.host for row in attention._unpatched()], [self.host])
        self.fake.systems[1]["errata"].append(erratum("SUSE-2"))
        self.read()
        self.assertEqual(len(attention._unpatched()), 2)
        PatchServer.objects.update(enabled=False)
        self.assertEqual(attention._unpatched(), [])

    def test_a_rule_can_ask_for_them(self):
        condition = rules.when("security_patches", "ge", 1)
        self.assertFalse(rules.holds(condition, rules.Facts(self.web, "<domain/>"), None))  # not known is not so
        self.read()
        for vm, holds in ((self.web, True), (self.db, False)):
            self.assertEqual(rules.holds(condition, rules.Facts(Instance.objects.get(pk=vm.pk), "<domain/>"), None), holds)

    def test_the_pages(self):
        self.read()
        page = self.client.get(reverse("patches:index"))
        self.assertContains(page, "1 system there is not in this panel")
        self.assertEqual([state.name for state in page.context["states"]], ["web.example.com", "srv1", "DB.example.com"])
        page = self.client.get(reverse("patches:detail", args=[self.state(self.web).pk]))
        self.assertContains(page, "CVE-2026-1, CVE-2026-2")
        self.assertContains(page, f"{self.fake.url}/rhn/systems/details/Overview.do?sid=1")
        PatchServer.objects.all().delete()
        PatchState.objects.all().delete()
        self.assertContains(self.client.get(reverse("patches:index")), "Connect a server")

    def test_the_settings_keep_the_password_and_do_not_show_it(self):
        url = reverse("patches:settings")
        page = self.client.get(url)
        self.assertNotContains(page, "secret")
        data = {"url": self.fake.url + "/rhn/", "username": "api", "password": "", "ca": self.fake.ca, "enabled": "on", "test": "1"}
        page = self.client.post(url, data, follow=True)
        self.assertContains(page, "the user sees 4 systems there")
        self.server.refresh_from_db()
        self.assertEqual((self.server.url, self.server.password, self.server.asked), (self.fake.url, "secret", True))
        # the saved password is not sent to another address
        page = self.client.post(url, {**data, "url": "https://other.example.com"})
        self.assertContains(page, "Enter the password again")
        for wrong in ({"url": "http://manager"}, {"url": "https://user:pw@manager"}, {"ca": "x"}):
            self.assertTrue(self.client.post(url, {**data, **wrong}).context["form"].errors, wrong)
        self.assertContains(self.client.post(url, {**data, "password": "wrong"}, follow=True), "cannot be read")
        self.client.post(reverse("patches:remove"))
        self.assertFalse(PatchServer.objects.exists())

    def test_who_may(self):
        self.read()
        user = User.objects.create_user("someone")
        self.client.force_login(user)
        pages = [reverse("patches:index"), reverse("patches:detail", args=[self.state(self.web).pk]), reverse("patches:settings")]
        self.assertEqual([self.client.get(url).status_code for url in pages], [403] * 3)
        user.user_permissions.add(Permission.objects.get(codename="manage_settings"))
        self.assertEqual([self.client.get(url).status_code for url in pages], [403, 403, 200])

    def test_read_now_is_left_to_the_worker(self):
        PatchServer.objects.update(tried_at=timezone.now())
        self.client.post(reverse("patches:read"))
        self.server.refresh_from_db()
        self.assertTrue(self.server.asked)
        with patch("patches.reader.read") as read:
            reader.run()
            reader._running.join(5)
        read.assert_called_once()
