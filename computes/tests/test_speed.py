"""How fast a host answers: the alarm when it is slow twice in a row, and the parts that the Diagnostics page times."""
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from computes import speed
from computes.models import Compute
from instances.monitoring import record
from instances.models import HostAlarm, HostSample
from operations.models import Operation


class SpeedTests(TestCase):
    def setUp(self):
        self.host, self.other, self.third = (Compute.objects.create(name=name, hostname=f"192.0.2.{n}", login="u", type=2, cluster="lab") for n, name in enumerate(("slow", "fast", "third"), 1))
        self.client.force_login(get_user_model().objects.create_superuser("boss"))

    def alarms(self):
        return list(HostAlarm.objects.filter(resolved_at=None).order_by("condition").values_list("condition", "detail"))

    def test_slow_twice_is_an_alarm_and_a_quick_answer_ends_it(self):
        with patch("operations.alerts.alert"):
            for ms in (1500, 1600):
                self.assertEqual(self.alarms(), [])
                record(self.host, {"answer_ms": ms, "lookup_ms": 5000 if ms == 1600 else 10})
            self.assertEqual(self.alarms(), [("slow:answer", "Slow to answer: 1.6 s for a small question")])
            record(self.host, {"answer_ms": 20, "lookup_ms": 5000})
            self.assertEqual(self.alarms(), [("slow:lookup", "Slow name lookup: 5.0 s to find its own name")])
            record(self.host, {"answer_ms": 20})  # not measured this time: it stays
            self.assertEqual(len(self.alarms()), 1)
            page = self.client.get(reverse("attention"))
            self.assertContains(page, "Slow name lookup: 5.0 s")
            self.assertContains(page, reverse("compute_diagnostics", args=[self.host.pk]) + "#speed")

    def test_what_is_slow_goes_by_the_other_hosts(self):
        """400 ms is slow beside hosts that take 20, and not where all are that far away."""
        before = HostSample.objects.create(compute=self.host, online=True, answer_ms=400)
        for ms, slow in ((20, True), (390, False)):
            for peer in (self.other, self.third):
                HostSample.objects.create(compute=peer, online=True, answer_ms=ms)
            self.assertEqual(bool(speed.found(self.host, {"answer_ms": 400}, before)), slow)
        self.assertEqual(speed.found(self.host, {"answer_ms": 200}, before), {})

    def test_the_starts_of_vms(self):
        now = timezone.now()
        for host, seconds in ((self.host, (5, 5, 10)), (self.other, (0, 1, 0))):
            for number, took in enumerate(seconds):
                Operation.objects.create(kind="instance.start", state="succeeded", submission_key=f"{host.pk}-{number}", intent={"compute": host.pk}, started_at=now - timedelta(seconds=took), finished_at=now)
        self.assertEqual((speed.starts(self.host), speed.starts(self.third)), ((5, 0, 3), None))

    def test_each_part_is_timed(self):
        wvm = MagicMock()
        with patch.object(Compute, "status", True), patch.object(Compute, "proxy", MagicMock(wvm=wvm)), patch("computes.speed.socket.getaddrinfo", side_effect=OSError), \
                patch("computes.speed.subprocess.run", return_value=MagicMock(returncode=0)) as ssh, patch("computes.speed.lookup", return_value=5012.0):
            rows = speed.measure(self.host)
            self.assertEqual([(row["ms"] is None, row["slow"]) for row in rows], [(True, False), (False, False), (False, False), (False, True)])
            self.assertEqual(ssh.call_args.args[0][-2:], ["192.0.2.1", "true"])
        with patch("computes.views.speed.measure", return_value=rows), patch.object(Compute, "status", False):
            page = self.client.post(reverse("compute_diagnostics", args=[self.host.pk]), {"measure": "1"})
        self.assertContains(page, "5 s</strong>")
        self.assertContains(page, "/etc/resolv.conf")
