"""static/css/themes holds every theme in dev/scss/molnheim-themes, compiled from
these sources with the pinned libsass (manage.py build_themes)."""

from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.db import connection
from django.test import SimpleTestCase, TestCase

from appsettings.management.commands.build_themes import SCSS, compile_theme
from appsettings.models import AppSettings
from appsettings.views import THEMES_DIR


class ThemeTests(SimpleTestCase):
    def test_the_shipped_themes_are_compiled_from_these_sources(self):
        themes = sorted(p.name for p in (SCSS / "molnheim-themes").iterdir() if p.is_dir())
        self.assertIn("zephyr", themes)
        self.assertEqual(sorted(p.name for p in THEMES_DIR.iterdir()), [f"{theme}.min.css" for theme in themes])
        for theme in themes:
            with self.subTest(theme=theme):
                self.assertEqual((THEMES_DIR / f"{theme}.min.css").read_text(), compile_theme(theme), "run manage.py build_themes")


class DefaultThemeTests(TestCase):
    def test_an_install_on_the_old_default_gets_the_new_one(self):
        setting = AppSettings.objects.filter(key="BOOTSTRAP_THEME")
        self.assertEqual(setting.get().value, "molnheim-light")
        forward = import_module("appsettings.migrations.0035_molnheim_theme").forward
        for before, after in (("zephyr", "molnheim-light"), ("darkly", "darkly")):
            setting.update(value=before)
            forward(apps, SimpleNamespace(connection=connection))
            self.assertEqual(setting.get().value, after)
