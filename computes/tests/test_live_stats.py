import subprocess
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from computes import hardware, live
from computes.models import Compute

OUTPUT = """clock 1234
cpu cpu 100 50
cpu cpu0 80 20
net bond1 1000 3000
io nvme0n1 12 20 100
clock 1236
cpu cpu 200 130
cpu cpu0 180 65
net bond1 1400 5000
io nvme0n1 16 28 1100
load 1.20 1.16 1.21 1/100
mhz 800
mem MemTotal: 8192
mem MemAvailable: 2048
mem SwapTotal: 1024
mem SwapFree: 512
fs 4096 2048 50% /srv
proc 3789 23 1024 5.3 qemu-kvm
Current active profile: virtual-host
"""


@patch.dict("os.environ", MOLNHEIM_HARDWARE_HOSTS="lab")
class LiveTests(TestCase):
    def setUp(self):
        self.host = Compute.objects.create(type=2, hostname="192.0.2.1", name="lab", login="root")
        self.url = reverse("compute_live", args=[self.host.pk])

    def test_usage(self):
        stats = live.parse(OUTPUT)
        self.assertEqual(stats["cpu"], 20)
        self.assertEqual(stats["cores"], [("cpu0", 55)])
        self.assertEqual(stats["net"][0][1:3], (200, 1000))
        self.assertEqual(stats["io"], [("nvme0n1", 1024, 2048, 50)])
        self.assertEqual(stats["memory"]["percent"], 75)
        self.assertEqual(stats["memory"]["swap"], 512 * 1024)
        self.assertEqual(stats["processes"][0][3], 1024 * 1024)
        self.assertEqual(stats["tuned"], "virtual-host")
        self.assertEqual(hardware.controller(OUTPUT)["TuneD"], "virtual-host")
        self.assertFalse(hardware.active_profile("No current active profile."))

    @patch("computes.hardware.probe", return_value=(OUTPUT, ""))
    def test_private_and_opt_in(self, probe):
        self.client.force_login(User.objects.create_user("viewer"))
        self.assertEqual(self.client.get(self.url, {"sample": 1}).status_code, 403)
        self.client.force_login(User.objects.create_superuser("operator", password="x"))
        with patch.dict("os.environ", MOLNHEIM_HARDWARE_HOSTS=""):
            self.assertEqual(self.client.get(self.url, {"sample": 1}).status_code, 404)
        self.assertContains(self.client.get(self.url), "pause-live")
        probe.assert_not_called()
        response = self.client.get(self.url, {"sample": 1})
        self.assertIn("no-store", response["Cache-Control"])
        for value in ("virtual-host", "qemu-kvm", "/srv", "bond1", "nvme0n1"):
            self.assertContains(response, value)
        probe.assert_called_once()

    def test_real_linux_counters_in_test_container(self):
        from pathlib import Path
        if not Path("/proc/stat").exists():
            self.skipTest("Linux only")
        data = subprocess.run(["sh", "-s"], input=live.SCRIPT, capture_output=True, text=True, timeout=9)
        stats = live.parse(data.stdout)
        self.assertTrue(stats["cores"])
        self.assertGreater(stats["memory"]["MemTotal"], 0)
        self.assertGreaterEqual(stats["cpu"], 0)
        self.assertLessEqual(stats["cpu"], 100)
