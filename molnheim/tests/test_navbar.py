# Modified for Molnheim.
"""The menu on every page: the page's own section marked, the count of unfinished jobs, the languages."""

from django.contrib.auth import get_user_model
from django.shortcuts import redirect
from django.test import RequestFactory, TestCase
from django.urls import reverse
from lxml import html

from computes.models import Compute
from molnheim.middleware import OwnPanelMiddleware
from operations.models import Operation


class NavbarTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.owner = users.create_user("navbar_owner", password="pw")
        self.other = users.create_user("navbar_other", password="pw")
        self.client.force_login(self.owner)

    def menu(self, url="/jobs/"):
        return html.fromstring(self.client.get(url).content).get_element_by_id("navbar")

    def job(self, user, state, key):
        Operation.objects.create(kind="test.noop", user=user, username=user.username, state=state,
                                 submission_key=key, resource="r", resource_label="c/vm")

    def test_the_pages_section_is_marked_for_eyes_and_screen_readers(self):
        current = self.menu().xpath('.//a[@aria-current="page"]')
        self.assertEqual([a.get("href") for a in current], ["/jobs/"])
        self.assertIn("active", current[0].get("class").split())

    def test_dashboard_and_instances_mark_their_own_link(self):
        for path in ("/", "/instances/"):
            with self.subTest(path=path):
                self.assertEqual(self.menu(path).xpath('.//a[@aria-current="page"]/@href'), [path])

    def test_jobs_shows_how_many_of_ones_own_jobs_are_not_finished(self):
        self.job(self.owner, Operation.QUEUED, "a")
        self.job(self.owner, Operation.RUNNING, "b")
        self.job(self.owner, Operation.SUCCEEDED, "c")
        self.job(self.other, Operation.RUNNING, "d")  # another user's job is not counted for this one
        badge = self.menu().xpath('.//a[@href="/jobs/"]//span[contains(@class, "badge")]')[0]
        self.assertEqual(badge.xpath('./span[@aria-hidden="true"]')[0].text, "2")
        self.assertEqual(badge.xpath('./span[@class="visually-hidden"]')[0].text, "Active jobs 2")

    def test_administration_sections_and_retired_pages(self):
        self.owner.is_superuser = True
        self.owner.save()
        nav = self.menu()
        self.assertEqual(nav.xpath('.//*[@data-count="alarms"]/ancestor::a/@href'), [reverse("attention")])  # where they are
        self.assertEqual(nav.get_element_by_id("administration").get("href"), reverse("appsettings"))
        self.assertFalse(nav.xpath('.//a[@href="/storage-pools/"]'))  # under Infrastructure, in the top bar too
        for name in ("admin:user_list", "admin:group_list", "admin:role_list", "admin:logs", "admin:tag_list"):
            self.assertNotIn(reverse(name), nav.xpath(".//a/@href"))
            page = html.fromstring(self.client.get(reverse(name)).content)
            self.assertTrue(page.xpath('//nav[@aria-label="Administration"]//a[contains(@class,"active")]'))
        for name in ("admin:tombstone_list", "instances:vm_report"):
            self.assertEqual(self.client.get(reverse(name)).status_code, 404)
        self.assertEqual(self.client.post(reverse("admin:tombstone_delete", args=[1])).status_code, 404)

    def test_backups_are_in_the_main_menu(self):
        self.assertFalse(self.menu().xpath('.//a[@href="/backups/"]'))  # only a superuser's
        self.owner.is_superuser = True
        self.owner.save()
        host = Compute.objects.create(name="h", hostname="192.0.2.1", login="u", type=2, customer="C", datacenter="S", cluster="K")
        backups = reverse("vmbackups:index")
        for url, marked in ((backups, backups), (reverse("vmbackups:policies"), backups), (reverse("instances:snapshot_schedules"), backups),
                            (reverse("vmbackups:panel"), reverse("appsettings")), (backups + f"?customer={host.customer}&site=S&cluster=K", reverse("computes") + "?inventory=1")):
            with self.subTest(url):
                self.assertEqual(self.menu(url).xpath('.//a[@aria-current="page"]/@href'), [marked])

    def test_administration_shows_the_parts_of_the_open_page(self):
        self.owner.is_superuser = True
        self.owner.save()
        for url, parts in ((reverse("admin:role_list"), ["Users", "Groups", "Roles"]), (reverse("admin:logs"), []), (reverse("index"), None)):
            menu = html.fromstring(self.client.get(url).content).xpath('//nav[@class="admin-menu"]')
            self.assertEqual([a.text_content() for a in menu[0].xpath(".//nav/a")] if menu else None, parts)

    def test_administration_opens_beside_the_page(self):
        self.owner.is_superuser = True
        self.owner.save()
        self.assertIn("data-admin-panel", self.menu().get_element_by_id("administration").attrib)
        users, settings = reverse("admin:user_list"), reverse("appsettings")
        self.assertNotIn("data-admin-panel", self.menu(users).get_element_by_id("administration").attrib)
        self.assertEqual(self.client.get(users)["X-Frame-Options"], "DENY")
        beside = self.client.get(users + "?panel=1")
        self.assertEqual(beside["X-Frame-Options"], "SAMEORIGIN")
        self.assertIn("frame-ancestors 'self'", beside["Content-Security-Policy"])
        self.assertContains(beside, 'class="admin-menu"')
        self.assertNotContains(beside, "molnheim-nav")
        framed = {"HTTP_REFERER": f"http://testserver{users}?panel=1", "HTTP_SEC_FETCH_DEST": "iframe"}
        # the next page, by a link or after a form, is known as one of the panel
        self.assertRedirects(self.client.get(settings + "?section=login", **framed), settings + "?section=login&panel=1", fetch_redirect_response=False)
        self.assertNotContains(self.client.post(reverse("admin:user_create"), {}, **framed), "molnheim-nav")  # with its errors
        # a page of another kind, a tab of its own and what the panel of a VM leads to are whole pages
        self.assertEqual(self.client.get(reverse("operations:jobs"), **framed)["X-Frame-Options"], "DENY")
        self.assertContains(self.client.get(settings, **{**framed, "HTTP_SEC_FETCH_DEST": "document"}), "molnheim-nav")
        self.assertContains(self.client.get(settings, **{**framed, "HTTP_REFERER": "http://testserver/instances/?new=1&panel=1"}), "molnheim-nav")

    def test_what_sets_up_the_backups_opens_beside_the_page(self):
        self.owner.is_superuser = True
        self.owner.save()
        policies, target = reverse("vmbackups:policies"), reverse("vmbackups:target_new")
        self.assertContains(self.client.get(reverse("vmbackups:index")), f'href="{policies}" data-own-panel="Backups"')
        page = html.fromstring(self.client.get(policies + "?panel=1").content)
        self.assertEqual(page.xpath('//nav[@aria-label="Backups"]/a/@href'), [policies, reverse("instances:snapshot_schedules"), reverse("vmbackups:targets")])
        self.assertEqual(self.client.get(policies)["X-Frame-Options"], "DENY")
        framed = {"HTTP_REFERER": f"http://testserver{policies}?panel=1", "HTTP_SEC_FETCH_DEST": "iframe"}
        self.assertRedirects(self.client.get(target, **framed), target + "?panel=1", fetch_redirect_response=False)
        # a sent form that leads to a page of another kind: the page beneath goes there
        job = OwnPanelMiddleware(lambda request: redirect("/jobs/1/"))
        request = RequestFactory().post(policies)
        self.assertEqual(job(request).status_code, 302)
        request.own_panel = request.in_panel = True
        done = job(request)
        self.assertContains(done, 'data-goto="/jobs/1/"')
        self.assertEqual(done["X-Frame-Options"], "SAMEORIGIN")
        self.assertEqual(OwnPanelMiddleware(lambda request: redirect(policies))(request).status_code, 302)

    def test_top_bar_tools(self):
        self.owner.is_superuser = True
        self.owner.save()
        nav = self.menu()
        self.assertTrue(nav.xpath('./ul[1]//a[@href="/jobs/"]'))
        self.assertTrue(nav.xpath('./ul[1]//a[@href="/"]//span[text()="Dashboard"]'))
        tools = nav.xpath('./ul[2]')[0]
        self.assertTrue(tools.xpath('./li/a[@aria-label="API"]'))
        self.assertTrue(tools.xpath('.//a[@aria-label="Profile"]'))
        self.assertEqual(tools.xpath('.//div[contains(@class,"dropdown-menu")]//a/@href'), [reverse("accounts:profile")])
        self.assertTrue(tools.xpath('.//form[@method="post"]'))

    def test_failed_badge_is_separate_and_successes_do_not_count(self):
        self.job(self.owner, Operation.SUCCEEDED, "s")
        self.job(self.other, Operation.FAILED, "other")
        self.assertFalse(self.menu().xpath('.//*[@data-count and not(@hidden)]'))
        self.job(self.owner, Operation.FAILED, "a")
        nav = self.menu()
        self.assertEqual(nav.xpath('.//*[@data-count and not(@hidden)]/@data-count'), ["failed"])
        self.assertTrue(nav.xpath('.//button[@aria-controls="work-jobs"]'))
        self.assertEqual(nav.xpath('.//*[@data-count="alarms"]/ancestor::button/@aria-controls'), ["work-jobs"])
        data = html.fromstring(self.client.get(reverse("activity")).content)
        self.assertEqual([data.get("data-" + key) for key in ("running", "failed", "alarms")], ["0", "1", "0"])

    def test_a_language_button_sets_the_language_and_comes_back_to_the_page(self):
        buttons = self.menu().xpath('.//form[@action="/i18n/setlang/"]//button[@name="language"]')
        self.assertFalse(buttons)
        answer = self.client.post("/i18n/setlang/", {"language": "tr"}, HTTP_REFERER="http://testserver/jobs/")
        self.assertEqual(answer["Location"], "http://testserver/jobs/")
        self.assertEqual(self.client.cookies["django_language"].value, "tr")
