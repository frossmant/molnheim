# Modified for Molnheim.
"""Source assets live in static/; collectstatic gathers them with the apps'
assets into STATIC_ROOT, outside the source tree."""

import tempfile
from pathlib import Path

from django.conf import settings
from django.contrib.staticfiles import finders
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings

from molnheim.static import VersionedStaticFiles

SOURCE = Path(settings.BASE_DIR) / "static"


class StaticFilesTestCase(SimpleTestCase):
    def test_static_root_is_not_the_source_dir(self):
        self.assertNotEqual(Path(settings.STATIC_ROOT).resolve(), SOURCE.resolve())
        self.assertIn(SOURCE, [Path(d) for d in settings.STATICFILES_DIRS])

    def test_no_collected_files_in_the_source_dir(self):
        for byproduct in ("staticfiles.json", "rest_framework"):
            self.assertFalse((SOURCE / byproduct).exists(), byproduct)
        self.assertEqual(list(SOURCE.rglob("*.gz")), [])

    def test_collectstatic_gathers_source_and_app_assets(self):
        with tempfile.TemporaryDirectory() as root, override_settings(STATIC_ROOT=root):
            call_command("collectstatic", "--noinput", verbosity=0)
            for name in ("css/molnheim.css", "rest_framework/css/bootstrap.min.css"):
                self.assertTrue((Path(root) / name).exists(), name)
        self.assertIsNotNone(finders.find("css/molnheim.css"))

    def test_an_address_changes_with_the_file(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "a.css"
            path.write_text("one")
            first = VersionedStaticFiles(location=root, base_url="/static/").url("a.css")
            self.assertRegex(first, r"^/static/a\.css\?v=[0-9a-f]{12}$")
            self.assertEqual(VersionedStaticFiles(location=root, base_url="/static/").url("a.css"), first)
            path.write_text("two")
            storage = VersionedStaticFiles(location=root, base_url="/static/")
            self.assertNotEqual(storage.url("a.css"), first)
            # what is not collected is asked for again each time; a directory is a part of an address
            for name in ("b.css", "", "../a.css", "a.css?x"):
                self.assertNotIn("?v=", storage.url(name), name)
