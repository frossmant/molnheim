"""What rehearse-update.sh looks at in a copy of the panel."""
import importlib.util
import subprocess
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from computes.models import Compute

ROOT = Path(settings.BASE_DIR)
spec = importlib.util.spec_from_file_location("rehearse", ROOT / "conf/docker/rehearse.py")
rehearse = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rehearse)


class RehearseTests(TestCase):
    def look(self, *expected):
        with redirect_stdout(StringIO()) as said:
            return rehearse.look(expected), said.getvalue()

    def test_a_good_copy(self):
        get_user_model().objects.create_superuser("operator")
        Compute.objects.create(name="kvm01", hostname="192.0.2.1", type=2, bmc_password="s3cret")
        wrong, said = self.look(1, 0, get_user_model().objects.count())
        self.assertEqual(wrong, [])
        self.assertIn(f"{len(rehearse.PAGES)} of {len(rehearse.PAGES)} pages open", said)
        self.assertEqual(self.look(9, 0, 1)[0], ["1 hosts, 9 before"])
        with override_settings(SECRET_KEY="another"), self.assertLogs("molnheim.sealed", "ERROR"):
            self.assertIn("cannot be read", self.look(1, 0, 1)[0][0])
        with patch("admin.views.render", side_effect=RuntimeError), self.assertLogs("django.request", "ERROR"):
            self.assertTrue(any("answers 500" in line for line in self.look(1, 0, 1)[0]))

    def test_nobody_to_sign_in(self):
        get_user_model().objects.update(is_active=False)
        self.assertIn("no superuser can sign in", self.look(0, 0, 0)[0])


class ScriptTests(unittest.TestCase):
    def test_it_is_plain_shell_and_says_how(self):
        script = str(ROOT / "rehearse-update.sh")
        subprocess.run(["sh", "-n", script], check=True)
        self.assertIn("Usage", subprocess.run(["sh", script, "--help"], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(subprocess.run(["sh", script, "--wrong"], capture_output=True).returncode, 2)
