from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.utils import timezone, translation

from computes import health
from computes.hardware import limited, parse
from computes.models import Compute
from instances import rules
from instances.alarm_words import RULES, messages, told
from instances.models import Instance
from operations.models import Alert, NotifyTarget
from operations.utils import words


class AlarmWordsTests(SimpleTestCase):
    def test_each_problem_has_words(self):
        data = {"disks": [{"name": "/dev/sda", "model": "WD (Red)", "passed": False, "warning": False, "wear": 95, "spare": 5, "least": 10, "waiting": 3, "unreadable": 0, "lost": 0}],
                "ports": [{"name": "eth0", "state": "down", "used": True}, {"name": "eth1", "state": "up", "used": True, "new": 12, "lost": 2}],
                "arrays": [{"name": "md0", "missing": 1, "all": 2, "state": "active"}, {"name": "tank", "missing": 0, "all": None, "state": "DEGRADED"}]}
        texts = [text for _what, text in health.problems(data)]
        for offset, since in ((5, 0), (-5, 0), (0, 0)):
            texts += [text for _what, text in health.problems({"clock": {"offset": offset, "since": since}})]
        texts += ["Hardware alert: eth0 · Network module 74.5 °C · Warning", "CPU at 95% (threshold 90%)", "Host unreachable", "SSH probe failed. Check host trust and login."]
        self.assertEqual(len(texts), 16)
        for text in texts:
            with self.subTest(text=text):
                self.assertTrue(any(rule.fullmatch(text) for rule, _text in RULES))

    def test_what_is_over(self):
        self.assertEqual(told("Recovered from Hardware alert: CPU · Core 0 90.0 °C · Warning · Recovered from Host unreachable"),
                         "Over: CPU · Core 0: 90.0 °C (Warning) · Over: Host unreachable")
        self.assertEqual(told("Something of a later version"), "Something of a later version")
        with translation.override("sv"):
            self.assertNotEqual(words(messages("Recovered from Host unreachable")), "Host unreachable")


class LevelTests(TestCase):
    def test_a_port_is_no_hurry_and_a_disk_is(self):
        from instances.monitoring import record

        NotifyTarget.objects.create(name="x", kind="email", events=["host.hardware"], repeat=0, language="sv")
        host = Compute.objects.create(name="lab", hostname="192.0.2.1", type=2)
        record(host, {}, {"problems": [["port eth0 link", "Network port eth0 has lost its link"], ["disk /dev/sda failing", "Disk /dev/sda reports that it is failing"]]})
        self.assertEqual(sorted(Alert.objects.values_list("level", flat=True)), ["critical", "warning"])
        record(host, {}, {"problems": []})
        self.assertEqual(Alert.objects.filter(resolved=True).count(), 1)


class ArrayTests(SimpleTestCase):
    def test_md_and_zfs(self):
        text = """@arrays
Personalities : [raid1]
md0 : active raid1 sdb1[1] sda1[0](F)
      1000 blocks super 1.2 [2/1] [U_]
      [=>....]  recovery = 12.6% (1/2) finish=1min
md126 : active raid1 sda[1] sdb[0]
      1000 blocks super external:/md127/0 [2/2] [UU]
md127 : inactive sdb[1](S) sda[0](S)
      6306 blocks super external:imsm
md3 : active raid0 sdc[0] sdd[1]
      2000 blocks 512k chunks
unused devices: <none>
zpool tank\tONLINE
zpool old\tDEGRADED
@clock
"""
        rows = health.arrays(text)
        self.assertEqual([(r["name"], r["missing"], health.broken(r)) for r in rows],
                         [("md0", 1, True), ("md126", 0, False), ("md3", 0, False), ("tank", 0, False), ("old", 0, True)])
        self.assertEqual(rows[0]["going"], "recovery 12.6%")

    def test_a_slow_fan(self):
        rows = limited(parse("@ipmitool\nFAN3 | 900 | RPM | ok\nFAN4 | 5000 | RPM | ok\n"), {"ipmitool|FAN3": 1000, "ipmitool|FAN4": 1000})
        self.assertEqual([(r["alarm"], r["status"]) for r in rows], [(True, "Warning"), (False, "Normal")])


class GuestTests(TestCase):
    def setUp(self):
        self.host = Compute.objects.create(name="lab", hostname="192.0.2.1", type=2)
        self.vm = Instance.objects.create(name="app", compute=self.host, uuid="u")

    ROWS = [{"mountpoint": mount, "type": kind, "used": used << 30, "total": total << 30} for mount, kind, used, total in (
        ("/", "btrfs", 92, 100), ("/home", "btrfs", 92, 100), ("/mnt/iso", "iso9660", 5, 5), ("/data", "xfs", 900, 1000), ("System Reserved", "NTFS", 1, 1), ("/boot", "ext4", 1, 1))]

    def test_the_full_ones_once_each(self):
        with patch("vrtManager.instance.filesystems_of", return_value=self.ROWS):
            self.assertTrue(self.vm.note_file_systems(None, 10000))
            self.assertFalse(self.vm.note_file_systems(None, 10100))
        self.vm.refresh_from_db()
        found = rules.check(rules.Facts(self.vm, "<domain><devices/></domain>"), [rules.BUILTIN["filesystem-full"]])
        self.assertEqual([(row.key, row.title) for row in found], [("fs-/", "File system in the guest almost full · /"), ("fs-/boot", "File system in the guest almost full · /boot")])
        self.assertEqual(rules.title_of("fs-/boot", "≥90%"), "File system in the guest almost full · /boot")

    def test_since_when_it_runs(self):
        now, told_at = timezone.now(), 1700000000
        self.vm.note_running(self.host, 5, None, now)
        self.assertIsNone(self.vm.running_since)  # it may have run for long
        self.vm.note_running(self.host, 5, told_at, now)
        self.assertEqual(self.vm.running_since, datetime.fromtimestamp(told_at, tz=dt_timezone.utc))
        other = Compute.objects.create(name="lab2", hostname="192.0.2.2", type=2)
        self.vm.note_running(other, 2, told_at + 999, now)
        self.assertEqual(self.vm.running_since.timestamp(), told_at)  # it migrated
        self.vm.note_running(other, 3, None, now)
        self.assertEqual(self.vm.running_since, now)
        self.vm.note_running(other, -1, None, now)
        self.assertIsNone(self.vm.running_since)
        self.vm.note_running(other, 4, None, now + timedelta(minutes=5))
        self.assertEqual(self.vm.running_since, now + timedelta(minutes=5))
