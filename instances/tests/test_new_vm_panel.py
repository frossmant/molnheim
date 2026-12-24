"""A new VM's steps beside the page it was asked from (vm_panel.js), and as pages of their own."""

from unittest.mock import patch

from computes.models import Compute
from django.contrib.auth import get_user_model
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from lxml import html

from molnheim.middleware import leave_panel, panel_steps

FRAMED = {"HTTP_REFERER": "http://testserver/instances/?new=1&panel=1", "HTTP_SEC_FETCH_DEST": "iframe"}


class NewVmPanelTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("steps", "s@example.com", "pw"))
        self.host = Compute.objects.create(name="kvm01", hostname="192.0.2.1", login="u", password="", type=1)
        for patcher in (patch("computes.models.wvmHostDetails", side_effect=OSError), ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_first_step_opens_in_the_panel_of_this_site_only(self):
        page = self.client.get(reverse("instances:index"), {"new": 1, "panel": 1})
        self.assertIn("frame-ancestors 'self'", page["Content-Security-Policy"])
        body = html.fromstring(page.content).find("body")
        self.assertIn("data-panel", body.attrib)
        self.assertIn("data-steps", body.attrib)
        self.assertEqual(body.xpath(".//nav[contains(@class, 'molnheim-nav')]"), [])
        alone = self.client.get(reverse("instances:index"), {"new": 1})
        self.assertIn("frame-ancestors 'none'", alone["Content-Security-Policy"])
        self.assertNotIn("data-panel", html.fromstring(alone.content).find("body").attrib)

    def test_a_step_a_link_of_the_panel_leads_to_stays_in_it(self):
        url = reverse("instances:index") + "?new=1&cluster=A%26B"
        self.assertRedirects(self.client.get(url, **FRAMED), url + "&panel=1", fetch_redirect_response=False)
        # the same link in a tab of its own is a page
        self.assertEqual(self.client.get(url, **{**FRAMED, "HTTP_SEC_FETCH_DEST": "document"}).status_code, 200)

    def test_the_lists_open_it_in_the_panel(self):
        page = html.fromstring(self.client.get(reverse("instances:index")).content)
        links = page.xpath("//a[contains(@href, 'new=1')]")
        self.assertTrue(links)
        for link in links:
            if "palette" not in (link.getparent().get("id") or ""):
                self.assertIn("data-vm-panel", link.attrib, link.get("href"))
        self.assertEqual(len(page.xpath("//*[@id='vm-panel']")), 1)


class LeavePanelTests(SimpleTestCase):
    @staticmethod
    @panel_steps
    def made(request):
        return leave_panel(request, "/computes/1/instances/")

    def test_the_page_beneath_goes_where_the_form_leads(self):
        request = RequestFactory().post("/instances/create/1/x86_64/q35/?panel=1")
        done = html.fromstring(self.made(request).content)
        self.assertEqual(done.xpath("//script/@data-goto"), ["/computes/1/instances/"])

    def test_a_page_of_its_own_goes_there_itself(self):
        done = self.made(RequestFactory().post("/instances/create/1/x86_64/q35/"))
        self.assertEqual((done.status_code, done["Location"]), (302, "/computes/1/instances/"))
