"""Switching a host in maintenance off, restarting it and switching it on; trying the BMC of a form."""
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from computes import bmc
from computes import hostpower
from computes.models import Compute
from instances.models import HostAlarm
from instances.monitoring import record
from vrtManager.util import OperationError


class HostPowerTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("power_admin", "a@example.com", "x")
        self.client.force_login(self.user)
        self.host = Compute.objects.create(name="kvm01", hostname="192.0.2.1", type=2, login="root", bmc_address="192.0.2.101", bmc_login="ADMIN", bmc_password="s3cret")

    def test_what_is_refused(self):
        with patch.object(Compute, "status", True), patch("computes.hostpower.running", return_value=["web"]):
            with self.assertRaisesMessage(OperationError, "in maintenance first"):
                hostpower.refuse(self.host, "off")
            self.host.maintenance_since = timezone.now()
            with self.assertRaisesMessage(OperationError, "web"):
                hostpower.refuse(self.host, "off")
        with patch.object(Compute, "status", False), self.assertRaisesMessage(OperationError, "does not reach"):
            hostpower.refuse(self.host, "restart")
        self.host.bmc_address = ""
        with self.assertRaisesMessage(OperationError, "only through its BMC"):
            hostpower.refuse(self.host, "on")

    def run_job(self, action):
        op = MagicMock(params={"compute": self.host.pk, "action": action})
        with patch("computes.hostpower.time.sleep"):
            return hostpower.HostPower().run(op, MagicMock())

    def test_off_is_no_fault_until_it_is_on_again(self):
        with patch("computes.hostpower.ask", return_value=False), patch("computes.hostpower.bmc.ask_off") as soft, patch("computes.hostpower.bmc.state", side_effect=["on", "off"]):
            self.run_job("off")
        soft.assert_called_once()
        self.host.refresh_from_db()
        self.assertIsNotNone(self.host.off_since)
        record(self.host, None)
        self.assertFalse(HostAlarm.objects.exists())
        with patch("computes.hostpower.bmc.switch") as switch, patch.object(Compute, "status", True):
            self.run_job("on")
        switch.assert_called_once()
        self.host.refresh_from_db()
        self.assertIsNone(self.host.off_since)
        record(self.host, None)
        self.assertTrue(HostAlarm.objects.filter(condition="offline").exists())

    def test_one_that_does_not_go_off_is_told_of_again(self):
        with patch("computes.hostpower.ask", return_value=True), patch("computes.hostpower.bmc.state", return_value="on"), patch("computes.hostpower.GOES", -1), \
                self.assertRaisesMessage(OperationError, "still on"):
            self.run_job("off")
        self.host.refresh_from_db()
        self.assertIsNone(self.host.off_since)

    def test_the_page(self):
        url = reverse("host_power", args=[self.host.pk])
        with patch.object(Compute, "status", True), patch("computes.hostpower.running", return_value=[]), patch("computes.lost.bmc.state", return_value="on"):
            self.assertContains(self.client.get(url), "Put the host in maintenance first")
            Compute.objects.update(maintenance_since=timezone.now())
            self.assertContains(self.client.get(url), 'value="restart"')
        with patch.object(Compute, "status", False), patch("computes.lost.bmc.state", return_value="off"):
            self.assertContains(self.client.get(url), 'value="on"')

    def test_trying_a_bmc_sends_the_kept_password_nowhere_else(self):
        url = reverse("try_bmc") + f"?host={self.host.pk}"
        with patch("computes.hostpower.bmc.state", return_value="on") as state:
            self.assertFalse(self.client.post(url, {"bmc_address": "192.0.2.66", "bmc_login": "ADMIN"}).json()["ok"])
            state.assert_not_called()
            self.assertTrue(self.client.post(url, {"bmc_address": "192.0.2.101", "bmc_login": "ADMIN"}).json()["ok"])
            self.assertEqual(state.call_args.args[0].bmc_password, "s3cret")
        with patch("computes.hostpower.bmc.state", side_effect=OperationError("The BMC of %(host)s does not answer", host="x")):
            self.assertIn("does not answer", self.client.post(url, {"bmc_address": "192.0.2.101", "bmc_login": "ADMIN"}).json()["text"])

    def test_the_host_tells_the_address_of_its_bmc(self):
        tool = ("@ipmitool\nSet in Progress         : Set Complete\nIP Address Source       : DHCP Address\nIP Address              : 192.0.2.101\nSubnet Mask             : 255.255.255.0\n"
                "Default Gateway IP      : 192.0.2.1\nID  Name\t     Callin  Link Auth\tIPMI Msg   Channel Priv Limit\n1                    false   false      true       ADMINISTRATOR\n"
                "2   ADMIN            true    false      true       ADMINISTRATOR\n3   guest one        true    false      true       USER\n")
        util = "@ipmiutil\nLan Param(3) IP address: 192 0 2 102 \nLan Param(4) IP addr src: 01 : Static\nUser Access(chan1,user2): 0f 02 01 14 : IPMI, Admin  (root)\n"
        self.assertEqual(bmc.told(tool), ("192.0.2.101", True, ["ADMIN"]))
        self.assertEqual(bmc.told(util), ("192.0.2.102", False, ["root"]))
        supermicro = ("Set in Progress         : Set Complete\nAuth Type Enable        : Callback : MD2 MD5 PASSWORD \n                        : Admin    : MD2 MD5 PASSWORD \n"
                      "IP Address Source       : Static Address      \nIP Address              : 192.0.2.71      \nSubnet Mask             : 255.255.255.0\n"
                      "Default Gateway IP      : 192.0.2.1\nBackup Gateway IP       : 0.0.0.0\n")  # an X10SDV
        self.assertEqual(bmc.told(supermicro), ("192.0.2.71", False, []))
        self.assertEqual(bmc.told("IP Address              : 0.0.0.0\nLan Param(3) IP address: 0 0 0 0 \n"), (None, False, []))
        url, form = reverse("find_bmc"), {"hostname": "192.0.2.1", "login": "root"}
        with patch("computes.bmc.subprocess.run") as run:
            run.return_value.returncode, run.return_value.stdout = 0, tool.encode()
            said = self.client.post(url, form).json()
            self.assertEqual((said["ok"], said["address"], said["login"], "DHCP" in said["text"]), (True, "192.0.2.101", "ADMIN", True))
            self.assertIn("root", run.call_args.args[0])
            run.return_value.stdout = b"@none\n"
            self.assertIn("neither", self.client.post(url, form).json()["text"])
            run.return_value.returncode = 255
            self.assertIn("Test SSH connection", self.client.post(url, form).json()["text"])
            run.reset_mock()
            self.assertFalse(self.client.post(url, {**form, "hostname": "-oProxyCommand=x"}).json()["ok"])
            run.assert_not_called()
