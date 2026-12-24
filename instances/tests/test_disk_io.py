from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from computes.models import Compute
from instances import disk_io
from instances.models import HostAlarm, HostSample
from instances.monitoring import record


def wvm(**disks):
    """A connection whose running VMs, by name, have read and written so many bytes."""
    return SimpleNamespace(getAllDomainStats=lambda kinds, flags: [
        (SimpleNamespace(UUIDString=lambda vm=vm: vm),
         {"block.count": 2, "block.0.name": "vda", "block.0.rd.bytes": total, "block.0.wr.bytes": 0,
          "block.1.name": "sda"})  # an empty drive has no counters
        for vm, total in disks.items()])


class RateTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch.dict(disk_io._last, clear=True))

    def worker(self, at, **disks):
        with patch("instances.disk_io.time.monotonic", return_value=at):
            return disk_io.host_rates(1, wvm(**disks))[0]

    def test_worker_averages_since_its_previous_reading(self):
        self.assertIsNone(self.worker(0, a=0, b=0))
        self.assertEqual(self.worker(100, a=150_000_000, b=50_000_000), 2)
        # b restarted: its counter began again and says nothing of the time between
        self.assertEqual(self.worker(200, a=250_000_000, b=1000), 1)
        # c is new
        self.assertEqual(self.worker(300, a=250_000_000, b=1000, c=9_000_000), 0)
        self.assertIsNone(self.worker(300 + disk_io.MAX_WINDOW + 1, a=1_000_000_000))

    def test_a_host_without_running_vms_does_no_io(self):
        self.worker(0)
        self.assertEqual(self.worker(10), 0)

    def test_live_reading(self):
        with patch("instances.disk_io.time.time", side_effect=[0, 5, 10]):
            value, token = disk_io.live_reading(wvm(a=0))
            self.assertIsNone(value)
            value, token = disk_io.live_reading(wvm(a=10_000_000), token)
            self.assertEqual(value, 2)
            self.assertIsNone(disk_io.live_reading(wvm(a=10_000_000, b=5), token)[0])


class HostTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("io-admin", "io@example.com", "pw"))
        self.host = Compute.objects.create(name="io", hostname="192.0.2.1", type=4, login="root", password="x")

    def test_io_is_recorded_and_shown_and_raises_no_alarm(self):
        with patch("instances.monitoring.alert"):
            record(self.host, {"cpu": 5, "memory": 6, "storage": 7, "disk_io": 1234.5})
        self.assertEqual(HostSample.objects.get().disk_io, 1234.5)
        self.assertFalse(HostAlarm.objects.exists())
        page = self.client.get("/", {"host": "all"})
        self.assertEqual([key for key, _rows in page.context["charts"]], ["cpu", "memory", "disk_io"])
        self.assertContains(page, "1234.5 MB/s")

    def test_live_answers_carry_a_sample_of_that_host_only(self):
        url = reverse("compute_graph", args=[self.host.pk])
        with patch("computes.views.ComputeManager.compute_graph", return_value="{}"), \
                patch.object(Compute, "proxy", MagicMock(wvm=wvm(a=0))) as proxy, \
                patch("instances.disk_io.time", MagicMock(time=MagicMock(side_effect=[0, 5, 10]))):
            token = self.client.get(url, {"disk_io": 1}).json()["io_sample"]
            proxy.wvm = wvm(a=5_000_000)
            self.assertEqual(self.client.get(url, {"disk_io": 1, "io_sample": token}).json()["disk_io"], 1)
            other = Compute.objects.create(name="io2", hostname="192.0.2.2", type=4, login="root", password="x")
            url = reverse("compute_graph", args=[other.pk])
            self.assertIsNone(self.client.get(url, {"disk_io": 1, "io_sample": token}).json()["disk_io"])
