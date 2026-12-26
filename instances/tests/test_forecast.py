"""The resource forecast: what a line through the days leads to, and the levels from everything down to a VM."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from computes import health
from computes.models import Cluster, Compute
from instances import forecast, traffic
from instances.models import HostSample, HostTraffic, Instance, PoolSample, SavedConfig, VMSample

GIB = 2**30


class LineTests(SimpleTestCase):
    def test_a_line_and_how_sure_it_is(self):
        self.assertIsNone(forecast.line([(1, 1), (2, 2), (3, 3), (4, 4)]))
        way = forecast.line([(day, 10 + day) for day in range(20)])
        self.assertEqual((round(way.at(30)), round(way.give(30)), way.reaches(90, 19, 0.03)), (40, 0, 61))
        rough = forecast.line([(day, 10 + day + (day % 2) * 6) for day in range(20)])
        self.assertGreater(rough.give(60), rough.give(20))
        self.assertIsNone(forecast.line([(day, 50) for day in range(20)]).reaches(90, 19, 0.03))

    def test_two_folders_of_one_volume_count_once(self):
        def pool(name, used, place="a", capacity=1000):
            return {"name": name, "place": place, "capacity": capacity, "used": used}
        groups = forecast.volumes([pool("img", 330), pool("iso", 331), pool("bck", 230), pool("other", 330, capacity=999), pool("img", 330, "b")])
        self.assertEqual([[row["name"] for row in group] for group in groups], [["img", "iso"], ["bck"], ["other"], ["img"]])


class LevelTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("fc_admin", "a@example.com", "x"))
        self.hosts = [Compute.objects.create(name=f"kvm0{n}", hostname=f"192.0.2.{n}", type=2, customer="Org", datacenter="S", cluster="C") for n in (1, 2)]
        self.vm = Instance.objects.create(name="app", compute=self.hosts[0], uuid="u", running_id="1:1")
        SavedConfig.objects.create(instance=self.vm, digest="x", xml="<domain><vcpu>4</vcpu><memory unit='KiB'>4194304</memory></domain>")
        now, today = timezone.now(), timezone.localdate()
        for day in range(20):
            for host, cores, cpu in ((self.hosts[0], 30, 60 - day), (self.hosts[1], 10, 20)):
                row = HostSample.objects.create(compute=host, online=True, cpu=cpu, memory=50, cores=cores, ram=64 * GIB)
                HostSample.objects.filter(pk=row.pk).update(at=now - timedelta(days=day))
                for name in ("img", "iso"):
                    PoolSample.objects.create(compute=host, name=name, day=today - timedelta(days=day), capacity=100 * GIB, used=(60 - day) * GIB)
            VMSample.objects.create(instance=self.vm, at=now - timedelta(days=day), cpu=70 - day, memory=30, network=5, disk_bytes=(20 - day) * GIB)

    def level(self, resource, **query):
        page = self.client.get(reverse("forecast", args=[resource]), query)
        self.assertEqual(page.status_code, 200)
        return page, page.context.get("level")

    def test_hosts_count_by_their_size_down_to_one(self):
        page, level = self.level("processors")
        self.assertEqual((round(level["seen"]["now"]), level["size"], level["given"]), (50, 40, 4))
        self.assertEqual([part["name"] for part in level["parts"]], ["Org"])
        page, level = self.level("processors", customer="Org", site="S", cluster="C")
        self.assertEqual([part["name"] for part in level["parts"]], ["kvm01", "kvm02"])
        self.assertNotIn("without", level)
        Cluster.objects.update(redundancy=[{"name": "All", "mode": "pool", "room": True, "sides": [{"hosts": [host.pk for host in self.hosts]}]}])
        level = self.level("processors", customer="Org", site="S", cluster="C")[1]
        self.assertEqual(round(level["without"]), 200)  # 20 of 40 cores in use, 10 left
        page, level = self.level("processors", host=self.hosts[0].pk)
        self.assertEqual((level["seen"]["left"], level["parts"]), (30, []))
        self.assertContains(page, "in 30 days")
        self.assertContains(page, "app")
        self.assertEqual(self.client.get(reverse("forecast"), {"customer": "Nobody"}).status_code, 404)

    def test_a_shared_volume_counts_once(self):
        page, level = self.level("storage")
        self.assertEqual((level["size"], level["seen"]["now"], level["seen"]["left"]), (100 * GIB, 60 * GIB, 40))
        self.assertContains(page, "On the same volume as iso")

    def test_the_vms_and_one_of_them(self):
        page, level = self.level("vms")
        self.assertEqual((level["vms"][0].left, round(level["vms"][0].looks["cpu"]["now"])), (20, 70))
        page = self.client.get(level["vms"][0].url)
        self.assertContains(page, "forecast-data-disk")
        self.assertEqual(self.client.get(reverse("forecast", args=["vms"]), {"vm": "999"}).status_code, 404)

    def test_the_ports(self):
        rows = health.ports("port eth0 up 3 0 0 0 0 1000 500 10000\nport eth1 up 3 0 0 0 0\nport eth2 down 3 0 0 0 0 0 0 -1\n")
        self.assertEqual([(row.get("bytes"), row.get("speed")) for row in rows], [(1500, 10000), (None, None), (0, None)])
        traffic._last.clear()
        traffic.note(self.hosts[0], rows, 1000)
        rows[0]["bytes"] += 75 * 10**9  # in 300 s: 2 Gbit/s
        traffic.note(self.hosts[0], rows, 1300)
        rows[0]["bytes"] = 5  # it restarted
        traffic.note(self.hosts[0], rows, 1600)
        kept = HostTraffic.objects.get()
        self.assertEqual((round(kept.mean), kept.readings, kept.speed), (2000, 1, 10000))
        page, level = self.level("network")
        self.assertEqual((round(level["seen"]["now"]), level["ports"][0]["percent"]), (5, 20))
        self.assertContains(page, "kvm01 · eth0")

    def test_a_pool_has_a_page_of_its_own(self):
        _page, level = self.level("storage", customer="Org", site="S", cluster="C")
        self.assertEqual([item["pool"]["name"] for item in level["charts"]], ["img", "iso"])
        page = self.client.get(level["pools"][0]["url"])
        self.assertEqual((page.context["pool"]["free"], page.context["seen"]["left"]), (40 * GIB, 40))
        self.assertContains(page, "forecast-data-pool")
        self.assertEqual(self.client.get(reverse("forecast", args=["storage"]), {"host": self.hosts[0].pk, "pool": "none"}).status_code, 404)

    def test_the_vms_together_and_what_each_was_given(self):
        other = Instance.objects.create(name="db", compute=self.hosts[1], uuid="v", running_id="1:2", vm_group="Data")
        SavedConfig.objects.create(instance=other, digest="x", xml="<domain><vcpu>2</vcpu><memory unit='KiB'>2097152</memory></domain>")
        VMSample.objects.create(instance=other, at=timezone.now(), cpu=50, memory=50, network=1, disk_bytes=5 * GIB)
        _page, level = self.level("vm-processors", customer="Org", site="S", cluster="C")
        self.assertEqual((round(level["seen"]["now"], 1), level["given"], level["percent"]), (3.8, 6, 63))  # 70% of 4 and 50% of 2
        self.assertEqual([(part["name"], part["count"]) for part in level["parts"]], [("No group", 1), ("Data", 1)])
        self.assertEqual([(vm.name, round(vm.used, 1)) for vm in level["vms"]], [("app", 2.8), ("db", 1.0)])
        _page, level = self.level("vm-storage")
        self.assertEqual(level["seen"]["now"], 25 * GIB)
        _page, level = self.level("vm-memory", customer="Org", site="S", cluster="C", group="Data")
        self.assertEqual([vm.name for vm in level["vms"]], ["db"])
        self.level("vm-network", host=self.hosts[0].pk)

    def test_each_side_leads_to_the_same_place_on_the_other(self):
        page, _level = self.level("memory", customer="Org")
        self.assertEqual([kind["url"] for kind in page.context["kinds"]], [reverse("forecast", args=[slug]) + "?customer=Org" for slug in ("memory", "vm-memory")])
        page, _level = self.level("vms", customer="Org")
        self.assertIn(reverse("forecast", args=["processors"]) + "?customer=Org", page.content.decode())

    def test_a_vm_in_detail(self):
        for slug, shown in (("vm-processors", "Busiest hour"), ("vm-memory", "Given"), ("vm-storage", "forecast-data-io"), ("vm-network", "Highest")):
            page = self.client.get(reverse("forecast", args=[slug]), {"vm": self.vm.pk})
            self.assertContains(page, shown)
        facts = {fact["title"]: fact["value"] for fact in self.client.get(reverse("forecast", args=["vm-processors"]), {"vm": self.vm.pk}).context["facts"]}
        self.assertEqual((facts["Given"], round(facts["Used"], 1), facts["Highest"]), (4, 2.8, 70))
