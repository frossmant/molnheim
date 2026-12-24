from datetime import datetime, timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from computes.models import Compute
from instances import summary
from instances.models import HostAlarm, Instance, PoolSample
from operations.alerts import message
from operations.models import Alert, NotifyTarget, Operation

MONDAY = datetime(2026, 12, 21, 8, 0)


class SummaryTests(TestCase):
    def send(self, at=MONDAY):
        with patch("instances.summary.timezone.localtime", return_value=timezone.make_aware(at)):
            summary.run()

    def test_once_on_monday_morning_to_those_who_want_it(self):
        self.send()
        self.assertFalse(Alert.objects.exists())
        NotifyTarget.objects.create(name="mail", kind="email", config={}, events=["panel.summary"])
        for at in (MONDAY - timedelta(hours=2), MONDAY + timedelta(days=1)):
            self.send(at)
        self.assertFalse(Alert.objects.exists())
        self.send()
        self.send(MONDAY + timedelta(hours=1))
        self.assertEqual(Alert.objects.count(), 1)

    def test_it_has_a_line_for_each_thing(self):
        target = NotifyTarget.objects.create(name="mail", kind="email", config={}, events=["panel.summary"])
        host = Compute.objects.create(name="kvm1", hostname="192.0.2.1", login="u", type=2)
        now = timezone.now()
        for n, state in enumerate((Operation.SUCCEEDED, Operation.SUCCEEDED, Operation.FAILED)):
            Operation.objects.create(kind="backup.create", resource=f"r{n}", resource_label="x", submission_key=str(n), state=state, finished_at=now)
        HostAlarm.objects.create(compute=host, condition="offline", detail="Offline", observed_at=now)
        Instance.objects.create(compute=host, name="old", uuid="u", oldest_snapshot=now - timedelta(days=60))
        for n in range(10):
            PoolSample.objects.create(compute=host, name="nas", day=timezone.localdate() - timedelta(days=9 - n), capacity=100 << 30, used=(80 + n) << 30)
        self.send(timezone.localtime(now).replace(tzinfo=None) if timezone.localtime(now).weekday() == 0 else MONDAY)
        found = message(target, Alert.objects.get())
        self.assertIn("The week in Molnheim", found["subject"])
        lines = found["text"].split("\n")
        self.assertIn("Backups: 2 taken, 1 failed", " ".join(lines))
        self.assertTrue(any("Storage pool nas: 89% used, full in 11 days" in line for line in lines), lines)
        self.assertTrue(any("kvm1" in line for line in lines))
        self.assertTrue(lines[-1].startswith("Needs attention now:"))
