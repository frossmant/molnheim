"""The image installs from conf/runtime.lock, and people and the tests from the requirements: both must name the same versions."""
import re
import unittest
from pathlib import Path

from django.conf import settings

CONF = Path(settings.BASE_DIR, "conf")


def pins(name):
    """{package: version} of the lines that name one version."""
    found = re.findall(r"^([\w.-]+)(?:\[[\w,-]+\])?==([^\s\\;]+)", (CONF / name).read_text(encoding="utf-8"), re.M)
    return {re.sub(r"[-_.]+", "-", package).lower(): version for package, version in found}


class RequirementsTests(unittest.TestCase):
    def test_the_lock_has_the_versions_of_the_requirements(self):
        wanted, locked = pins("requirements.txt") | pins("requirements-ldap.txt"), pins("runtime.lock")
        self.assertGreater(len(wanted), 10)
        self.assertEqual({package: locked.get(package) for package in wanted}, wanted, "conf/runtime.lock is out of date: run the command at its top")
