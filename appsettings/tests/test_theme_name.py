# Modified for Molnheim.
"""The settings page picks one of the prebuilt themes in static/css/themes;
every page links the chosen theme's file."""

from appsettings.models import AppSettings
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from lxml import html


class ThemeNameTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_superuser("th-admin", "th@example.com", "pw"))
        self.before = AppSettings.objects.get(key="BOOTSTRAP_THEME").value

    def theme_link(self, url):
        (href,) = html.fromstring(self.client.get(url).content).xpath("//link[@id='molnheim_css']/@href")
        return href

    def test_sign_in_brand_follows_the_panel_theme(self):
        anonymous = self.client_class()
        for theme, logo in (("darkly", "logo-dark.svg"), ("zephyr", "logo.svg"),
                            ("catppuccin-latte", "logo.svg"), ("catppuccin-frappe", "logo-dark.svg"),
                            ("catppuccin-macchiato", "logo-dark.svg"), ("catppuccin-mocha", "logo-dark.svg")):
            with self.subTest(theme=theme):
                self.client.post(reverse("appsettings"), {"BOOTSTRAP_THEME": theme})
                page = anonymous.get(reverse("accounts:login"))
                self.assertContains(page, f"/static/brand/{logo}")
                self.assertContains(page, "js/login_form.js", count=1)
                self.assertNotContains(page, "js/tablesort.min.js")
                self.assertNotContains(page, "js/jquery.js")

    def test_a_name_that_is_not_a_theme_is_refused(self):
        for theme in ("../../etc", "flatly.min.css", "nope", ""):
            with self.subTest(theme=theme):
                self.client.post(reverse("appsettings"), {"BOOTSTRAP_THEME": theme})
                self.assertEqual(AppSettings.objects.get(key="BOOTSTRAP_THEME").value, self.before)

    def test_pages_link_the_chosen_theme(self):
        self.assertEqual(self.theme_link(reverse("appsettings")), "/static/css/themes/molnheim-light.min.css")
        self.client.post(reverse("appsettings"), {"BOOTSTRAP_THEME": "flatly"})
        self.assertEqual(AppSettings.objects.get(key="BOOTSTRAP_THEME").value, "flatly")
        self.assertEqual(self.theme_link(reverse("appsettings")), "/static/css/themes/flatly.min.css")

    def test_personal_theme_does_not_change_default(self):
        url = reverse("accounts:profile")
        self.client.post(url, {"personal_theme": "catppuccin-mocha"})
        self.assertIn("catppuccin-mocha", self.theme_link(url))
        self.assertEqual(AppSettings.objects.get(key="BOOTSTRAP_THEME").value, self.before)
        self.client.post(url, {"personal_theme": "../../bad"})
        self.assertIn("catppuccin-mocha", self.theme_link(url))
        self.client.post(url, {"personal_theme": ""})
        self.assertIn(self.before, self.theme_link(url))
