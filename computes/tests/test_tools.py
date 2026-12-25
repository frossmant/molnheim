import subprocess

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from computes import tools
from computes.models import Compute
from instances.models import HostSample


class ToolsTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("tools_admin", "a@example.com", "x"))
        self.host = Compute.objects.create(name="kvm01", hostname="192.0.2.1", type=2, login="root", watch_hardware=True)

    def told(self, *has):
        HostSample.objects.all().delete()
        HostSample.objects.create(compute=self.host, online=True, hardware={"tools": list(has), "readings": []})

    def test_the_script_and_what_it_tells(self):
        done = subprocess.run(["sh", "-s"], input="echo x\n" + tools.READ + "echo @arrays\n", capture_output=True, text=True, check=True)
        self.assertIsInstance(tools.parse(done.stdout), list)
        self.assertEqual(tools.parse("x\n@tools\nhas ipmitool\nhas zypper\nhas rm\n@arrays\nhas bmc\n"), ["ipmitool", "zypper"])
        self.assertIsNone(tools.parse("x\n"))

    def test_what_is_missing_and_how_it_is_installed(self):
        self.assertEqual(tools.missing(None), [])
        rows = tools.missing(["bmc", "zypper", "ethtool", "sensors"])
        self.assertEqual([row["tool"] for row in rows], ["ipmi", "smartctl"])
        self.assertEqual(tools.command(rows, ["zypper"]), "zypper install ipmitool smartmontools")
        self.assertEqual([row["tool"] for row in tools.missing(["bmc", "ipmiutil", "ethtool", "sensors", "smartctl"])], ["ipmitool"])
        self.assertEqual(tools.missing(["ethtool", "sensors", "smartctl"]), [])  # no BMC: nothing to ask

    def test_health_and_the_form(self):
        form = reverse("compute_update", args=[self.host.pk])
        self.assertNotContains(self.client.get(form), "neither ipmitool")
        self.told("bmc", "zypper", "sensors", "smartctl", "ethtool")
        page = self.client.get(reverse("attention"))
        self.assertContains(page, 'data-item="tools"')
        self.assertContains(page, "zypper install ipmitool")
        self.assertContains(self.client.get(form), "neither ipmitool")
        self.client.post(reverse("snooze"), {"kind": "tools", "key": self.host.pk, "days": "7"})
        self.assertNotContains(self.client.get(reverse("attention")), 'data-item="tools"')
        self.told("bmc", "zypper", "ipmiutil", "sensors", "smartctl", "ethtool")
        self.assertEqual(tools.unread(), [])
        self.assertNotContains(self.client.get(form), "neither ipmitool")
