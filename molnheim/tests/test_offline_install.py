# Modified for Molnheim.
import subprocess

from django.conf import settings
from django.test import SimpleTestCase


class OfflineInstallTests(SimpleTestCase):
    def test_stage_and_upgrade_without_an_engine(self):
        subprocess.run(["sh", "dev/test-offline-install.sh"], cwd=settings.BASE_DIR,
                       check=True, timeout=30)
