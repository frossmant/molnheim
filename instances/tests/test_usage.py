from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import libvirt
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
from lxml import etree

from accounts.models import UserInstance
from computes.models import Compute
from instances import attention, forecast, rules, usage
from instances.fixes import _smaller
from instances.models import Instance, PoolSample, VMSample

GIB = 2**30


def stats(cpu, disk, net, size=GIB):
    return {"cpu.time": cpu, "vcpu.current": 2, "block.count": 1, "block.0.name": "vda", "block.0.rd.bytes": disk, "block.0.wr.bytes": 0,
            "block.0.physical": size, "net.count": 1, "net.0.name": "vnet0", "net.0.rx.bytes": net, "net.0.tx.bytes": 0}


class Base(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("u-admin", "u@example.com", "pw")
        self.client.force_login(self.admin)
        self.host = Compute.objects.create(name="u", hostname="192.0.2.1", type=4, login="root", password="x",
                                           customer="C", datacenter="S", cluster="K")
        self.vm = Instance.objects.create(compute=self.host, name="u-vm", uuid="u1")


class VMUsageTests(Base):
    def test_a_reading_is_the_average_since_the_one_before(self):
        with patch.dict(usage._last, clear=True):
            usage.note(self.vm, stats(0, 0, 0), 40.0, now=0)
            usage.note(self.vm, stats(300 * 10**9, 600 * 10**6, 300 * 10**6), None, now=300)
            usage.note(self.vm, stats(10**9, 5, 5), 100.0, now=600)  # restarted: its counters began again
        first, second, third = VMSample.objects.order_by("pk")
        self.assertEqual((first.cpu, first.memory, first.disk_io, first.disk_bytes), (None, 60, None, GIB))
        self.assertEqual((second.cpu, second.memory, second.disk_io, second.network), (50, None, 2, 8))
        self.assertEqual((third.cpu, third.memory, third.disk_io), (None, 0, None))

    def test_the_running_guest_is_asked_for_its_memory_once(self):
        domain = MagicMock()
        xml = "<domain id='1'><devices><memballoon model='{}'>{}</memballoon></devices></domain>"
        self.assertTrue(usage.ask_for_memory(domain, xml.format("virtio", "")))
        domain.setMemoryStatsPeriod.assert_called_once_with(usage.GUEST_PERIOD, libvirt.VIR_DOMAIN_AFFECT_LIVE)
        for other in (xml.format("virtio", "<stats period='5'/>"), xml.format("none", ""), "<domain><devices/></domain>"):
            self.assertFalse(usage.ask_for_memory(domain, other))

    def test_older_readings_become_hourly_then_daily_averages(self):
        now = timezone.now()
        hour = (timezone.localtime(now) - timedelta(days=8)).replace(minute=0, second=0, microsecond=0)
        day = (timezone.localtime(now) - timedelta(days=70)).replace(hour=0, minute=0, second=0, microsecond=0)
        VMSample.objects.bulk_create(
            [VMSample(instance=self.vm, at=hour + timedelta(minutes=5 * i), cpu=i, disk_bytes=i) for i in range(12)]
            + [VMSample(instance=self.vm, at=day + timedelta(hours=i), level=1, cpu=i) for i in range(5)]
            + [VMSample(instance=self.vm, at=now, cpu=1), VMSample(instance=self.vm, at=now - timedelta(days=366), level=2)])
        for _ in range(2):  # the second pass finds nothing to do
            usage.retain(now)
            self.assertEqual(list(VMSample.objects.order_by("at").values_list("level", "cpu", "disk_bytes")),
                             [(2, 2, None), (1, 5.5, 11), (0, 1, None)])

    def test_the_series_is_thinned_and_only_for_those_who_see_the_details(self):
        now = timezone.now()
        VMSample.objects.bulk_create(VMSample(instance=self.vm, at=now - timedelta(minutes=5 * i), cpu=10, memory=None) for i in range(2000))
        url = reverse("instances:usage", args=[self.vm.pk])
        points = self.client.get(url, {"hours": 168}).json()["points"]
        self.assertLessEqual(len(points), usage.POINTS + 1)
        self.assertEqual(points[0][1:3], [10, None])
        self.assertEqual(self.client.get(url, {"hours": "x"}).json()["hours"], 24)
        user = get_user_model().objects.create_user("u-user")
        self.client.force_login(user)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(reverse("instances:compare")).status_code, 404)
        UserInstance.objects.create(instance=self.vm, user=user)
        self.assertEqual(self.client.get(url).status_code, 200)
        page = self.client.get(reverse("instances:compare"), {"vm": [self.vm.pk, 999, "x"]})
        self.assertEqual(page.context["chosen"], [self.vm])


    def test_the_list_shows_the_last_reading_of_running_vms_to_those_who_see_the_details(self):
        now = timezone.now()
        VMSample.objects.create(instance=self.vm, at=now - timedelta(minutes=20), cpu=80, memory=80)
        self.vm.info = [1, 4 * 2**20, 2 * 2**20, 2, 0]
        self.assertEqual(usage.current([self.vm]), {})  # too old
        VMSample.objects.create(instance=self.vm, at=now - timedelta(minutes=5), cpu=10, memory=10)
        VMSample.objects.create(instance=self.vm, at=now, cpu=12.4, memory=50)
        self.assertEqual(usage.current([self.vm]), {self.vm.pk: {
            "cpu": 12.4, "cpu_text": "12%", "memory": 50, "memory_text": "1\xa0GiB", "memory_note": "",
            "disk": None, "disk_text": None, "disk_more": ""}})
        VMSample.objects.create(instance=self.vm, at=now, cpu=12.4, memory=50, disk_io=0.02, disk_ms=3.42)
        VMSample.objects.create(instance=self.vm, at=now, memory=25)  # the first after the worker started again
        kept = usage.current([self.vm])[self.vm.pk]
        self.assertEqual([kept[key] for key in ("cpu", "memory", "disk", "disk_text", "disk_more")], [12.4, 25, 0.02, "20 kB/s", "3.4 ms"])
        self.assertEqual([usage.speed(value) for value in (0, 1.25, 438.4)], ["0 kB/s", "1.2 MB/s", "438 MB/s"])
        VMSample.objects.create(instance=self.vm, at=now, cpu=12.4, held=25)  # its guest reports none
        held = usage.current([self.vm])[self.vm.pk]
        self.assertEqual((held["memory"], held["memory_text"]), (25, "512\xa0MiB"))
        self.assertIn("Held on the host", held["memory_note"])

        def read(rows, *args, **kwargs):
            for row in rows:
                row.info = [1, 4 * 2**20, 2 * 2**20, 2, 0]
        with patch("instances.views.utils.read_list_rows", side_effect=read), patch("instances.views.utils.vm_states", return_value={}):
            for scope in ({}, {"compute": self.host.pk}):
                answer = self.client.get(reverse("instances:states"), {"fleet": 1, "line": 1, **scope}).json()
                self.assertEqual(answer["usage"][str(self.vm.pk)]["cpu"], 12.4)
                self.assertIn("fleet-line", answer["fleet"])
            user = get_user_model().objects.create_user("u-list")
            self.client.force_login(user)
            self.assertEqual(self.client.get(reverse("instances:states"), {"fleet": 1}).json()["usage"], {})
        self.vm.info = [5, 4 * 2**20, 2 * 2**20, 2, 0]
        self.assertEqual(usage.current([self.vm]), {})  # off

    def test_the_list_tells_a_vm_s_job_and_how_far_it_is_to_those_who_see_the_vm(self):
        from operations.claims import instance_key
        from operations.models import Claim, Operation

        other = Instance.objects.create(compute=self.host, name="u-other", uuid="u2")
        for vm, total in ((self.vm, 200), (other, None)):
            job = Operation.objects.create(kind="backup.create", state=Operation.RUNNING, resource=instance_key(vm.uuid),
                                           submission_key=vm.name, progress_done=86, progress_total=total)
            Claim.objects.create(operation=job, resource=job.resource, mode=Claim.EXCLUSIVE)
        user = get_user_model().objects.create_user("u-jobs")
        UserInstance.objects.create(instance=self.vm, user=user)
        with patch("instances.views.utils.read_list_rows"), patch("instances.views.utils.vm_states", return_value={}):
            def working():
                return self.client.get(reverse("instances:states"), {"fleet": 1, "line": 1}).json()["working"]
            self.assertEqual({uuid: job.get("percent") for uuid, job in working().items()}, {"u1": 43, "u2": None})
            self.client.force_login(user)
            self.assertEqual(list(working()), ["u1"])

    def test_a_month_of_little_use_says_the_vm_is_larger_than_needed(self):
        now = timezone.now()
        xml = "<domain><vcpu>8</vcpu><memory>8388608</memory></domain>"
        VMSample.objects.bulk_create(VMSample(instance=self.vm, at=now - timedelta(hours=2 * i), level=1, cpu=5 + (i == 9) * 7, memory=20)
                                     for i in range(240))
        def found():
            sized = [rules.BUILTIN["cpu-oversized"], rules.BUILTIN["memory-oversized"]]
            return {row.key: row for row in rules.check(rules.Facts(self.vm), sized)}
        with patch.object(Instance, "inst_xml", xml):
            self.assertIn("2 of its 8 vCPUs", found()["oversized-cpu"].text)
            self.assertIn("3072 MiB of its 8192", found()["oversized-memory"].text)
            page = self.client.get(reverse("tuning_review", args=[self.vm.pk]), {"tab": "resources"})
            self.assertContains(page, "More vCPUs than it uses")
            self.assertContains(page, "data-remediate", count=2)
            change = _smaller(self.vm, etree.fromstring(xml), found()["oversized-cpu"], "")
            self.assertEqual([change[key] for key in ("fix", "amount", "least", "most")], ["vcpu", 2, 1, 7])
            VMSample.objects.create(instance=self.vm, at=now, cpu=80, memory=70)  # one peak is enough to keep it
            self.assertEqual(found(), {})
            VMSample.objects.filter(at__lt=now - timedelta(days=10)).delete()
            self.assertEqual(found(), {})


class ForecastTests(Base):
    def fill(self, host, name, sizes, capacity=100 * GIB):
        today = timezone.localdate()
        PoolSample.objects.bulk_create(PoolSample(compute=host, name=name, day=today - timedelta(days=len(sizes) - 1 - i),
                                                  capacity=capacity, used=size * GIB) for i, size in enumerate(sizes))

    def test_a_growing_pool_has_a_day_it_is_full(self):
        other = Compute.objects.create(name="u2", hostname="192.0.2.2", type=4, login="root", password="x",
                                       customer="C", datacenter="S", cluster="K")
        for host in (self.host, other):  # one share, mounted on both
            self.fill(host, "nas", range(70, 90))
        self.fill(self.host, "still", [50] * 20)
        self.fill(self.host, "new", [10, 20, 30])
        rows = {row["name"]: row for row in forecast.pools()}
        self.assertEqual((rows["nas"]["left"], rows["nas"]["growth"], len(rows["nas"]["hosts"])), (11, 7 * GIB, 2))
        self.assertEqual((rows["still"]["left"], rows["still"]["known"]), (None, True))
        self.assertEqual((rows["new"]["left"], rows["new"]["known"]), (None, False))
        self.assertEqual([row["name"] for row in forecast.filling()], ["nas"])
        page = self.client.get(reverse("storage_forecast"), follow=True)
        self.assertContains(page, "in 11 days")
        self.assertContains(page, "Collecting: 3 days")
        self.assertContains(self.client.get(reverse("attention")), "89% used, full in 11 days at this pace")

    def test_an_enlarged_pool_is_judged_from_then_on(self):
        today = timezone.localdate()
        PoolSample.objects.bulk_create(PoolSample(compute=self.host, name="p", day=today - timedelta(days=20 - i),
                                                  capacity=(100 if i < 18 else 200) * GIB, used=(50 + i) * GIB) for i in range(21))
        self.assertFalse(forecast.pools()[0]["known"])

    def test_the_vms_that_grew(self):
        now = timezone.now()
        VMSample.objects.create(instance=self.vm, at=now - timedelta(days=9), disk_bytes=GIB)
        VMSample.objects.create(instance=self.vm, at=now, disk_bytes=3 * GIB)
        self.assertEqual([(vm.name, vm.more) for vm in forecast.growth()], [("u-vm", 2 * GIB)])

    def test_a_pool_is_measured_once_a_day_and_kept_as_last_read(self):
        class Pool:
            refreshed, used = 0, 5
            def name(self): return "p"
            def refresh(self, _flags): Pool.refreshed += 1
            def info(self): return [2, 10, Pool.used, 5]
        connection = SimpleNamespace(listAllStoragePools=lambda _flags: [Pool()])
        with patch.object(Compute, "connection", connection):
            usage.note_pools(self.host)
            Pool.used = 7
            usage.note_pools(self.host)
        self.assertEqual((Pool.refreshed, PoolSample.objects.get().used), (1, 7))


class OldSnapshotTests(Base):
    def test_acknowledged_until_the_oldest_is_another(self):
        old = timezone.now() - timedelta(days=40)
        Instance.objects.filter(pk=self.vm.pk).update(oldest_snapshot=old)
        self.assertContains(self.client.get(reverse("attention")), "Old snapshots")
        self.assertEqual(attention.count(), 1)
        self.client.post(reverse("acknowledge_snapshots", args=[self.vm.pk]))
        self.assertEqual(attention.count(), 0)
        Instance.objects.filter(pk=self.vm.pk).update(oldest_snapshot=old + timedelta(days=1))
        self.assertEqual(attention.count(), 1)


class OldestSnapshotTests(SimpleTestCase):
    def test_reads_the_creation_times(self):
        snaps = [SimpleNamespace(getXMLDesc=lambda _f, t=t: f"<s><creationTime>{t}</creationTime></s>") for t in (20, 10)]
        domain = SimpleNamespace(snapshotNum=lambda _f: len(snaps), listAllSnapshots=lambda _f: snaps)
        self.assertEqual(usage.oldest_snapshot(domain).timestamp(), 10)
        snaps.clear()
        self.assertIsNone(usage.oldest_snapshot(domain))
