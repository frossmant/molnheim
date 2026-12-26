"""The BMC of a host, the TPM of a VM started elsewhere, and the clusters that cannot lose a host."""
import subprocess
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from computes import bmc, focus, lost, redundancy
from computes.forms import HostForm
from computes.models import Cluster, Compute
from instances.models import HostSample, Instance, SavedConfig
from logs.models import Logs
from vrtManager.util import OperationError


def said(text, code=0):
    return subprocess.CompletedProcess([], code, text.encode(), b"")


class BmcTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("bmc_admin", "a@example.com", "x"))
        self.host = Compute.objects.create(cluster="lab", name="kvm01", hostname="192.0.2.1", type=2, login="root", bmc_address="192.0.2.101",
                                           bmc_login="ADMIN", bmc_password="s3cret")

    def test_the_password_is_not_on_the_command_line(self):
        with patch("computes.bmc.subprocess.run", return_value=said("Chassis Power is on\n")) as run:
            self.assertEqual(bmc.state(self.host), "on")
        self.assertNotIn("s3cret", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["env"]["IPMI_PASSWORD"], "s3cret")

    def test_what_is_not_understood_is_no_state(self):
        for answer in (said("", 1), said("Chassis Power is\n"), said("")):
            with patch("computes.bmc.subprocess.run", return_value=answer), self.assertRaises(OperationError):
                bmc.state(self.host)
        with patch("computes.bmc.subprocess.run", side_effect=FileNotFoundError), self.assertRaisesMessage(OperationError, "no ipmitool"):
            bmc.state(self.host)
        self.host.bmc_address = "-x"
        with patch("computes.bmc.subprocess.run") as run, self.assertRaises(OperationError):
            bmc.state(self.host)
        run.assert_not_called()

    def test_off_is_waited_for(self):
        answers = [said("Chassis Power is on"), said("Chassis Power Control: Down/Off"), said("Chassis Power is on"), said("Chassis Power is off")]
        with patch("computes.bmc.subprocess.run", side_effect=answers), patch("computes.bmc.time.sleep"):
            bmc.switch(self.host, bmc.OFF)
        with patch("computes.bmc.subprocess.run", return_value=said("Chassis Power is on")), patch("computes.bmc.time.sleep"), self.assertRaisesMessage(OperationError, "did not change"):
            bmc.switch(self.host, bmc.OFF, wait=-1)

    def lose(self):
        for online, ago in ((True, 10), (False, 5)):
            row = HostSample.objects.create(compute=self.host, online=online)
            HostSample.objects.filter(pk=row.pk).update(at=timezone.now() - timedelta(minutes=ago))

    def test_a_host_its_bmc_calls_on_is_not_lost(self):
        self.lose()
        with patch.object(Compute, "status", False), patch("computes.lost.answers", return_value=False):
            with patch("computes.lost.bmc.state", return_value="on"), self.assertRaisesMessage(OperationError, "is switched on"):
                lost.refuse_alive(self.host)
            for state in ({"return_value": "off"}, {"side_effect": OperationError("silent")}):
                with patch("computes.lost.bmc.state", **state):
                    self.assertIsNotNone(lost.refuse_alive(self.host))

    def test_only_a_lost_host_is_switched_and_only_by_its_name(self):
        url = reverse("host_failure", args=[self.host.pk])
        with patch("computes.lost.bmc.switch") as switch, patch.object(Compute, "status", False):
            self.client.post(url, {"power": "off", "name": "kvm01"})
            self.lose()
            self.client.post(url, {"power": "off", "name": "other"})
            switch.assert_not_called()
            self.client.post(url, {"power": "off", "name": "kvm01"})
            switch.assert_called_once()
        self.assertTrue(Logs.objects.filter(message__contains="switch its power off through its BMC").exists())
        with patch("computes.lost.bmc.switch") as switch, patch.object(Compute, "status", True):
            self.client.post(url, {"power": "off", "name": "kvm01"})
            switch.assert_not_called()

    def test_the_kept_password_does_not_go_to_another_address(self):
        cluster = Cluster.objects.get(name="lab")
        data = {"type": 2, "name": "kvm01", "hostname": "192.0.2.1", "login": "root", "placement": cluster.pk, "bmc_login": "ADMIN"}
        with patch.object(Compute, "clean"):
            self.assertIn("bmc_password", HostForm({**data, "bmc_address": "192.0.2.66"}, instance=self.host).errors)
            form = HostForm({**data, "bmc_address": "192.0.2.101"}, instance=Compute.objects.get(pk=self.host.pk))
            self.assertTrue(form.is_valid(), form.errors)
            self.assertEqual(form.cleaned_data["bmc_password"], "s3cret")
            form = HostForm({**data, "bmc_address": ""}, instance=Compute.objects.get(pk=self.host.pk))
            self.assertTrue(form.is_valid(), form.errors)
            self.assertEqual(form.cleaned_data["bmc_password"], "")
        self.assertNotIn("s3cret", self.client.get(reverse("compute_update", args=[self.host.pk])).content.decode())


class TpmTests(TestCase):
    XML = "<domain><devices><tpm model='tpm-crb'><backend type='emulator' version='2.0'/></tpm></devices></domain>"

    def test_a_tpm_goes_only_with_a_backup_of_it(self):
        self.assertIn("TPM", lost.stays(self.XML, "u"))
        with patch("computes.lost.tpm_backup", return_value=object()):
            self.assertIsNone(lost.stays(self.XML, "u"))

    def test_the_state_replaces_what_was_there(self):
        conn, pool = MagicMock(), MagicMock()
        pool.listVolumes.return_value = ["tpm2-00.permall", ".lock"]
        conn._tpm_pool.return_value.__enter__.return_value = pool
        with patch("vrtManager.backup.remove_files") as remove:
            lost.put_tpm(conn, "u", {"tpm2-00.permall": b"x"})
        remove.assert_called_once_with(pool, ["tpm2-00.permall"])
        self.assertEqual(conn.upload_volume.call_args.args[1:3], ("tpm2-00.permall", b"x"))

    def test_what_a_backup_has_is_checked(self):
        import hashlib
        file = SimpleNamespace(dev="tpm2-00.permall", volume="v", sha256=hashlib.sha256(b"x").hexdigest())
        backup = MagicMock()
        backup.files.filter.return_value = [file]
        with patch("computes.lost.tpm_backup", return_value=backup), patch("vrtManager.backup.target_pool"), patch("vrtManager.backup.get_file", return_value=b"x") as get:
            self.assertEqual(lost.tpm_of_backup(None, MagicMock(), "u"), {"tpm2-00.permall": b"x"})
            get.return_value = b"y"
            with self.assertRaisesMessage(OperationError, "damaged"):
                lost.tpm_of_backup(None, MagicMock(), "u")
            backup.target.pool_on.return_value = None
            with self.assertRaisesMessage(OperationError, "cannot read a backup"):
                lost.tpm_of_backup(None, MagicMock(), "u")


class LossTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("loss_admin", "a@example.com", "x"))
        self.a, self.b = (Compute.objects.create(cluster="lab", name=name, hostname=f"192.0.2.{n}", type=2) for n, name in ((1, "kvm01"), (2, "kvm02")))
        self.vms = [Instance.objects.create(name=f"vm{n}", compute=self.a, uuid=f"u{n}") for n in range(3)]
        for vm in self.vms:
            vm.info = (1, 4 << 20, 4 << 20, 2)
            SavedConfig.objects.create(instance=vm, digest="x", xml="<domain><memory>4194304</memory><devices/></domain>")
        self.group(everyone=True, room=True)

    def group(self, **changes):
        group = {"name": "All", "mode": "pool", "same": False, "both": False, "sides": [{"hosts": [self.a.pk, self.b.pk]}], **changes}
        Cluster.objects.filter(pk=Cluster.of(self.a).pk).update(redundancy=[group], failover={"All": ["All"]})
        redundancy.tidy()
        self.a.refresh_from_db()
        self.b.refresh_from_db()

    def ask(self, free, hosts=None):
        hosts = {self.a.pk: self.a, self.b.pk: self.b} if hosts is None else hosts
        with patch("computes.views.read_fleet", return_value=([self.a, self.b], hosts, self.vms, {}, {self.a.pk: 0, self.b.pk: free}, {})), \
                patch("computes.reach.Reach.refusal", return_value=None):
            lost.run()
        self.a.refresh_from_db()

    def test_told_acknowledged_and_told_again_for_other_vms(self):
        self.ask((9 << 20) + 1)
        self.assertEqual(self.a.loss["stuck"], ["vm2"])
        page = self.client.get(reverse("attention"))
        self.assertContains(page, "1 of its 3 running VMs fits on no other host")
        self.client.post(reverse("acknowledge_many", args=["loss"]), {"id": self.a.pk})
        self.assertEqual(lost.unsafe(), [])
        Compute.objects.update(loss={**self.a.loss, "at": 0})
        self.ask((5 << 20) + 1)
        self.assertEqual([row["stuck"] for row in lost.unsafe()], [["vm1", "vm2"]])

    def test_the_policy_and_remote_restart_of_single_vms(self):
        cluster = Cluster.of(self.a)
        balance = reverse("availability") + f"?site={cluster.datacenter}&customer=&cluster=lab"
        self.ask(0)
        self.assertEqual(len(self.a.loss["stuck"]), 3)
        self.assertContains(self.client.get(reverse("attention")), "fit on no other host")
        self.group(everyone=False, room=False)
        Compute.objects.update(loss={})
        self.assertEqual(lost.unsafe(), [])
        with patch("computes.views.read_fleet") as read:
            lost.run()
            read.assert_not_called()
        # one VM is to start elsewhere: only it is asked of, and it gets the room there is
        self.client.post(reverse("instances:bulk_restart"), {"action": "restart_on", "vm": self.vms[2].pk})
        self.ask((5 << 20) + 1)
        self.assertEqual((self.a.loss["all"], self.a.loss["stuck"]), (1, []))
        Compute.objects.update(loss={})
        self.ask(0)
        self.assertEqual(self.a.loss["stuck"], ["vm2"])
        with patch("computes.views.read_fleet", return_value=([], {}, [], {}, {}, {})):
            self.assertContains(self.client.get(balance), "1 of 3")
        self.client.post(reverse("instances:bulk_restart"), {"action": "restart_policy", "vm": self.vms[2].pk})
        self.assertEqual(lost.unsafe(), [])
        self.assertEqual(list(focus.restarted([self.a])), [])
        # it needs another host to start on
        Cluster.objects.get_or_create(name="elsewhere", datacenter=cluster.datacenter, customer="")
        Compute.objects.filter(pk=self.b.pk).update(cluster="elsewhere")
        redundancy.tidy()
        page = self.client.post(reverse("instances:bulk_restart"), {"action": "restart_on", "vm": self.vms[2].pk}, follow=True)
        self.assertContains(page, "The hosts of these VMs are in no redundancy group: vm2")
        self.assertEqual(list(focus.restarted([self.a])), [])
        self.client.force_login(get_user_model().objects.create_user("plain"))
        self.assertNotEqual(self.client.get(reverse("cluster_redundancy", args=[cluster.pk])).status_code, 200)

    def test_a_host_that_is_away_changes_nothing(self):
        self.ask((5 << 20) + 1)
        Compute.objects.update(loss={**self.a.loss, "at": 0})
        self.ask(0, hosts={self.a.pk: self.a})
        self.assertEqual(self.a.loss["stuck"], ["vm1", "vm2"])
        self.assertGreater(self.a.loss["at"], 1)
        with patch("computes.views.read_fleet") as read:
            lost.run()
            read.assert_not_called()
