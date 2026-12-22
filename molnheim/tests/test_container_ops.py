from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import PropertyMock, patch

from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase

from computes.models import Compute
from molnheim.environment import SECRET_NAMES, apply_aliases


class SecretsTests(SimpleTestCase):
    def test_files(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "secret"
            path.write_bytes(b" $value #  \r\n")
            for name in SECRET_NAMES:
                key = "MOLNHEIM_" + name
                env = {key + "_FILE": str(path)}
                apply_aliases(env)
                self.assertEqual(env[key], " $value #  ")
                self.assertNotIn(key + "_FILE", env)

    def test_conflict_or_invalid_secret_fails_closed(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "secret"
            source = {"MOLNHEIM_SECRET_KEY_FILE": str(path)}
            for value in (None, "", "line\nline", "a\x00b"):
                if value is not None:
                    path.write_text(value)
                with self.assertRaises(ImproperlyConfigured):
                    apply_aliases(source.copy())
            path.write_text("hidden")
            for name in ("SECRET_KEY", "MOLNHEIM_SECRET_KEY"):
                with self.assertRaises(ImproperlyConfigured) as error:
                    apply_aliases({**source, name: "hidden"})
                self.assertNotIn("hidden", str(error.exception))


class OperationsTests(TestCase):
    def test_host_diagnostics(self):
        Compute.objects.create(name="lab", hostname="192.0.2.1", type=1, login="root", password="hidden")
        out = StringIO()
        with patch.object(Compute, "status", new_callable=PropertyMock) as status:
            call_command("panel_ops", "hosts-list", stdout=out)
            status.assert_not_called()
            status.return_value = True
            call_command("panel_ops", "hosts-test", "lab", stdout=out)
            status.return_value = False
            with self.assertRaises(CommandError):
                call_command("panel_ops", "hosts-test", stdout=out)
            with self.assertRaises(CommandError):
                call_command("panel_ops", "hosts-test", "missing", stdout=out)
        self.assertIn("lab  192.0.2.1  online", out.getvalue())
        self.assertIn("unreachable", out.getvalue())
        self.assertNotIn("hidden", out.getvalue())
