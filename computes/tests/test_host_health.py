"""The disks, network ports and clock of a host, and a sensor's own limit and page."""
import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from computes import hardware, health, tools
from computes.models import Compute
from computes.sensors import arranged
from instances.models import HostAlarm, HostSample
from instances.monitoring import record

NVME = {"model_name": "Samsung 980", "serial_number": "SECRET", "smart_status": {"passed": True}, "temperature": {"current": 44}, "power_on_time": {"hours": 2839},
        "nvme_smart_health_information_log": {"critical_warning": 0, "percentage_used": 7, "available_spare": 100, "available_spare_threshold": 10, "media_errors": 0}}
SATA = {"model_name": "WD Red", "smart_status": {"passed": True}, "rotation_rate": 5400, "ata_smart_attributes": {"table": [
    {"id": 5, "name": "Reallocated_Sector_Ct", "value": 100, "raw": {"value": 0}}, {"id": 197, "name": "Current_Pending_Sector", "value": 100, "raw": {"value": 8}}]}}
CORES = """@sensors
coretemp-isa-0000
Package id 0:  +57.0°C  (high = +86.0°C, crit = +96.0°C)
Core 0:  +56.0°C  (high = +86.0°C, crit = +96.0°C)
Core 1:  +57.0°C  (high = +86.0°C, crit = +96.0°C)
Core 2:  +55.0°C  (high = +86.0°C, crit = +96.0°C)
pch_haswell-virtual-0
temp1:        +81.0°C
"""


def answers(**disks):
    return "".join(f"@disk /dev/{name}\n{json.dumps(told)}\n" for name, told in disks.items())


class DiskTests(TestCase):
    def test_what_is_kept_and_what_is_wrong(self):
        rows = health.disks(answers(nvme0=NVME, sda=SATA))
        self.assertEqual([(r["name"], r["wear"], r["temperature"], r["hours"]) for r in rows], [("/dev/nvme0", 7, 44, 2839), ("/dev/sda", None, None, None)])
        self.assertNotIn("SECRET", str(rows))
        self.assertEqual([what for what, _text in health.problems({"disks": rows})], ["disk /dev/sda unreadable"])

    def test_a_failing_and_a_worn_disk(self):
        worn = json.loads(json.dumps(NVME))
        worn["nvme_smart_health_information_log"].update(percentage_used=95, available_spare=9)
        rows = health.disks(answers(nvme0=worn, sda={**SATA, "smart_status": {"passed": False}}))
        self.assertEqual([what for what, _text in health.problems({"disks": rows})],
                         ["disk /dev/nvme0 worn", "disk /dev/nvme0 spare", "disk /dev/sda failing", "disk /dev/sda unreadable"])

    def test_a_sleeping_disk_is_as_it_was(self):
        before = health.disks(answers(sda=SATA))
        self.assertEqual(health.disks(answers(sda={"smartctl": {"exit_status": 2}}), before), before)
        self.assertEqual(health.disks("@disk /dev/sda\n{broken\n@disk ../etc\n{}\n"), [])

    def test_the_life_of_a_sata_ssd(self):
        told = {**SATA, "rotation_rate": 0, "ata_smart_attributes": {"table": [{"id": 177, "name": "Wear_Leveling_Count", "value": 88, "raw": {"value": 90}}]}}
        self.assertEqual(health.disks(answers(sda=told))[0]["wear"], 12)


class PortTests(TestCase):
    def test_new_errors_and_a_lost_link_are_told_and_end(self):
        first = health.ports("port eth0 up 1 100 0 5 0\nport eth1 up 1 0 0 0 0\nport eth2 down 1 0 0 0 0\n", now=1000)
        self.assertEqual(health.problems({"ports": first}), [])
        second = health.ports("port eth0 up 3 160 0 900 0\nport eth1 down 2 0 0 0 0\nport eth2 down 1 0 0 0 0\n", first, now=1300)
        self.assertEqual([what for what, _text in health.problems({"ports": second})], ["port eth0 errors", "port eth0 changes", "port eth1 link"])
        third = health.ports("port eth0 up 3 160 0 900 0\nport eth1 up 3 0 0 0 0\n", second, now=1600)
        self.assertEqual([what for what, _text in health.problems({"ports": third})][:2], ["port eth0 errors", "port eth0 changes"])
        later = health.ports("port eth0 up 3 160 0 900 0\nport eth1 up 3 0 0 0 0\n", third, now=1600 + 3700)
        self.assertEqual(health.problems({"ports": later}), [])

    def test_a_restart_counts_from_nothing(self):
        first = health.ports("port eth0 up 9 5000 0 0 0\n", now=1000)
        self.assertEqual(health.problems({"ports": health.ports("port eth0 up 2 0 0 0 0\n", first, now=1300)}), [])


class ClockTests(TestCase):
    def test_within_the_time_the_probe_took_nothing_is_known_to_differ(self):
        self.assertEqual(health.clock("started 1700000000.5\nNTPSynchronized=yes\nended 1700000004.1\n", 1700000000, 1700000005), {"offset": 0, "synced": True})

    def test_ahead_behind_and_not_kept(self):
        for shift, offset in ((20, 19.1), (-20, -19.5)):
            row = health.clock(f"started {1700000000.5 + shift}\nended {1700000004.1 + shift}\n", 1700000000, 1700000005)
            self.assertEqual((row["offset"], row["since"]), (offset, 1700000005))
            self.assertEqual(health.problems({"clock": row}, 1700000100), [])
            self.assertEqual(len(health.problems({"clock": row}, 1700000700)), 1)
        self.assertIn("since", health.clock("started 1700000000.5\nNTPSynchronized=no\nended 1700000004.1\n", 1700000000, 1700000005))


class CollectTests(TestCase):
    def setUp(self):
        self.host = Compute.objects.create(name="lab", hostname="192.0.2.1", type=2, login="root", password="x", watch_hardware=True)
        self.client.force_login(get_user_model().objects.create_superuser("operator", "ops@example.org", "test"))

    @patch("computes.hardware.probe")
    def test_the_disks_are_asked_once_an_hour_and_kept(self, probe):
        probe.return_value = (CORES + "@ports\nport eth0 up 1 0 0 0 0\n@clock\n@smart\n" + answers(sda=SATA), "")
        data = hardware.collect(self.host)
        self.assertIn("smartctl", probe.call_args.args[1])
        self.assertEqual([row["name"] for row in data["disks"]], ["/dev/sda"])
        record(self.host, {}, data)
        self.assertEqual(HostAlarm.objects.get(resolved_at=None).detail, "Disk /dev/sda (WD Red) could not read all of its data (8 errors)")
        probe.return_value = (CORES + "@ports\nport eth0 up 1 0 0 0 0\n@clock\n", "")
        again = hardware.collect(self.host)
        self.assertNotIn("@smart\n", probe.call_args.args[1])
        self.assertEqual(again["disks"], data["disks"])
        record(self.host, {}, {**again, "problems": []})
        self.assertFalse(HostAlarm.objects.filter(resolved_at=None).exists())

    def test_the_whole_script_runs(self):
        with tempfile.TemporaryDirectory() as folder:
            net = Path(folder, "net")
            for name in ("eth0", "vf0"):
                (net / name / "device").mkdir(parents=True)
                (net / name / "statistics").mkdir()
                for file, value in (("operstate", "up"), ("carrier_changes", "3"), *((f"statistics/{x}", "7") for x in ("rx_errors", "tx_errors", "rx_dropped", "tx_dropped"))):
                    (net / name / file).write_text(value + "\n")
            (net / "vf0" / "device" / "physfn").mkdir()
            tool = Path(folder, "smartctl")
            tool.write_text("#!/bin/sh\nif [ \"$1\" = --scan ]; then echo '/dev/sda -d scsi # x'; echo '/dev/bus/0 -d megaraid,8 # x'; exit; fi\ncat <<'END'\n"
                            + json.dumps(SATA, indent=2) + "\nEND\nexit 4\n")
            os.chmod(tool, 0o755)
            script = (health.STARTED + hardware.REMOTE + tools.READ + health.PORTS + health.CLOCK + health.ENDED + health.SMART).replace(
                "/sys/class/net", str(net)).replace("PATH=", f"PATH={folder}:")
            out = subprocess.run(["sh", "-s"], input=script, text=True, capture_output=True, check=True).stdout
        text, _, smart = out.partition("\n@smart\n")
        self.assertEqual([(row["name"], row["errors"], row["dropped"], row["changes"]) for row in health.ports(text)], [("eth0", 14, 14, 3)])
        self.assertEqual([row["name"] for row in health.disks(smart)], ["/dev/sda", "/dev/bus/0 megaraid,8"])
        self.assertRegex(text, r"(?m)^started \d+")

    def test_the_cores_are_one_row_and_their_limit_is_shared(self):
        sample = HostSample.objects.create(compute=self.host, online=True, hardware={"readings": hardware.parse(CORES)})
        groups = arranged(self.host, sample)["groups"]
        rows = {row.get("cores") or row["name"]: row for row in groups[0][1]}
        self.assertEqual((rows["0–2"]["low"], rows["0–2"]["value"]), (55, 57))
        page = self.client.get(rows["0–2"]["url"])
        self.assertContains(page, "coretemp-isa-0000 · Cores 0–2")
        self.assertEqual(len(self.client.get(rows["0–2"]["url"] + "&fragment=points").json()["points"]), 1)
        self.client.post(rows["0–2"]["url"], {"limit": "50"})
        self.host.refresh_from_db()
        limited = hardware.limited(hardware.parse(CORES), self.host.sensor_limits)
        self.assertEqual([row["name"][-6:] for row in limited if row["alarm"]], ["Core 0", "Core 1", "Core 2"])
        self.assertEqual(str(arranged(self.host, sample)["groups"][0][0]), "Warnings")
        self.client.post(rows["0–2"]["url"], {"limit": ""})
        self.host.refresh_from_db()
        self.assertEqual(self.host.sensor_limits, {})

    def test_a_higher_limit_quiets_only_the_limit(self):
        rows = [row for row in hardware.parse("@ipmitool\nCPU | 86.000 | degrees C | nc\nPCH | 86.000 | degrees C | ok\n")]
        limits = {hardware.key_of(row): 95 for row in rows}
        self.assertEqual([row["alarm"] for row in hardware.limited(rows, limits)], [True, False])

    def test_the_page_of_a_host_shows_it_all(self):
        data = {"readings": hardware.parse(CORES), "disks": health.disks(answers(nvme0=NVME, sda=SATA)), "ports": health.ports("port eth0 up 1 0 0 3 0\n"),
                "clock": {"offset": 12, "synced": True, "since": 1}}
        data["problems"] = health.problems(data)
        HostSample.objects.create(compute=self.host, online=True, hardware=data, warnings=["hardware"])
        page = self.client.get(reverse("index"), {"host": self.host.pk})
        for text in ("Samsung 980", "2839 h", "Its clock is 12 seconds ahead", "could not read all of its data", "Cores 0–2"):
            self.assertContains(page, text)
