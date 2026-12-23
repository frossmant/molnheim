from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from libvirt import VIR_DOMAIN_SHUTOFF_CRASHED

from computes import automation
from computes.models import Cluster, Compute
from instances.models import HostSample, Instance
from operations.models import Operation


class AutomationTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_superuser("operator")
        self.client.force_login(self.owner)
        self.a = Compute.objects.create(cluster="lab", name="a", hostname="192.0.2.1", type=4)
        self.b = Compute.objects.create(cluster="lab", name="b", hostname="192.0.2.2", type=4)
        self.cluster = Cluster.objects.get(name="lab")
        self.hosts = {h.pk: h for h in (self.a, self.b)}
        self.vm = Instance.objects.create(name="web", compute=self.a, uuid="web-uuid")
        self.vm.info = (1, 200, 200, 2)
        self.fleet = ([self.a, self.b], self.hosts, [self.vm], {self.a.pk: [900, 6], self.b.pk: [100, 1]},
                      {self.a.pk: 100, self.b.pk: 900}, {self.a.pk: (1000, 8), self.b.pk: (1000, 8)})

    def test_inventory_snapshot_warning_is_scoped_to_host_and_uuid(self):
        from instances.monitoring import sample_guests
        from unittest.mock import Mock

        domain = Mock()
        domain.snapshotNum.return_value = 0
        domain.UUIDString.return_value = self.vm.uuid
        domain.XMLDesc.return_value = '<domain><devices><disk type="block"><target dev="vda"/></disk></devices></domain>'
        self.a.connection = Mock()
        self.a.connection.getAllDomainStats.return_value = [(domain, {})]
        sample_guests(self.a)
        with patch("instances.views.utils.vm_states", return_value={}):
            response = self.client.get(reverse("instances:states"), {"inventory": "1"})
            self.assertIn("Disk vda", response.json()["warnings"][f"{self.a.pk}:{self.vm.uuid}"])
        domain.XMLDesc.return_value = "<domain><devices/></domain>"
        sample_guests(self.a)
        self.vm.refresh_from_db()
        self.assertEqual(self.vm.disk_warning, "")

    def test_opt_in_and_confirmed_crash_only(self):
        with patch("computes.views.read_fleet", return_value=self.fleet) as read:
            automation.run()
            read.assert_not_called()
            self.client.post(reverse("balance"), {"save_automation": self.cluster.pk, "recover": "on"})
            self.assertEqual(Operation.objects.get().result, {"action": "automation: recover on, balance off"})
            automation.run()
            self.cluster.refresh_from_db()
            self.vm.info = (5, 200, 0, 2)
            self.vm.state_and_reason = (5, 1)
            now = timezone.now() + timedelta(minutes=5)
            automation.evaluate(self.cluster, self.owner, now)
            self.assertFalse(Operation.objects.exclude(kind="panel.change").exists())
            self.vm.state_and_reason = (5, VIR_DOMAIN_SHUTOFF_CRASHED)
            self.hosts.pop(self.a.pk)
            automation.evaluate(self.cluster, self.owner, now)
            self.assertFalse(Operation.objects.exclude(kind="panel.change").exists())
            self.hosts[self.a.pk] = self.a
            automation.evaluate(self.cluster, self.owner, now)
            self.assertEqual(Operation.objects.exclude(kind="panel.change").get().kind, "instance.recover_crash")

    @patch("computes.automation.safe_destination", return_value=True)
    def test_balance_requires_two_samples_and_capacity(self, safe):
        now = timezone.now()
        for host, memory in ((self.a, 95), (self.b, 40)):
            HostSample.objects.create(compute=host, online=True, memory=memory, cpu=40)
        self.assertIsNone(automation.move_candidate(*self.fleet[1:], now))
        for host, memory in ((self.a, 95), (self.b, 40)):
            HostSample.objects.create(compute=host, online=True, memory=memory, cpu=40)
        self.assertEqual(automation.move_candidate(*self.fleet[1:], now), (self.vm.pk, self.a.pk, self.b.pk))
        self.fleet[4][self.b.pk] = 220
        self.assertIsNone(automation.move_candidate(*self.fleet[1:], now))

    def test_queued_move_rechecks_capacity(self):
        from instances.jobs import AutoBalance
        from vrtManager.util import OperationError

        self.cluster.automation = {"owner": self.owner.pk, "balance": True, "changed": 0}
        self.cluster.save()
        self.b.capacity = {"memory": 1024000, "assigned": {"running": 900000}}
        op = SimpleNamespace(user=self.owner, user_id=self.owner.pk, created_at=timezone.now(),
                             params={"policy": self.cluster.pk, "instance": self.vm.pk, "target": self.b.pk})
        with patch("instances.jobs.MigrateInstance.precheck"), patch("instances.jobs._instance", return_value=self.vm), \
                patch("instances.jobs.Compute.objects.get", return_value=self.b), self.assertRaises(OperationError):
            AutoBalance().precheck(op, None)
