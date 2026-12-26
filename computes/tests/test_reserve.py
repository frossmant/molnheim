from types import SimpleNamespace

from django.test import SimpleTestCase

from computes.inventory import choose_host


class CapacityTests(SimpleTestCase):
    def setUp(self):
        self.hosts = [SimpleNamespace(pk=i, site_name="A", customer="", cluster="lab",
                                      maintenance=False, read_only=False, status=True,
                                      shown_capacity={"memory": 8192, "cpus": 4,
                                                      "assigned": {"running": ram}, "vcpus": {"running": cpu}})
                      for i, ram, cpu in [(1, 1024, 4), (2, 4096, 1)]]

    def test_preferences(self):
        self.assertEqual(choose_host(self.hosts, "balanced"), 2)
        self.assertEqual(choose_host(self.hosts, "memory"), 1)
        self.assertEqual(choose_host(self.hosts, "cpu"), 2)
        self.assertIsNone(choose_host(self.hosts, "manual"))
        self.hosts[1].maintenance = True
        self.hosts[0].read_only = True
        self.assertIsNone(choose_host(self.hosts, "balanced"))
