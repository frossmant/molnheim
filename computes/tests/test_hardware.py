from unittest.mock import patch

from django.test import TestCase

from computes.hardware import collect, controller, faults, parse
from computes.models import Compute
from instances.models import HostSample
from instances.monitoring import record


SAMPLE = """@sensors
i350bb-pci-0600
Adapter: PCI adapter
loc1:         +63.0°C  (high = +120.0°C, crit = +110.0°C)

nvme-pci-0100
Adapter: PCI adapter
Composite:    +33.9°C  (low  = -20.1°C, high = +83.8°C)
                       (crit = +88.8°C)
Sensor 2:     +54.9°C
coretemp-isa-0000
Package id 0:  +52.0°C  (high = +86.0°C, crit = +96.0°C)
pch_haswell-virtual-0
temp1:        +76.5°C
@ipmitool
FAN 1 | 2000.000 | RPM | ok | na | 300 | 400 | na | na | na
CPU | 83.000 | degrees C | nc | na | na | na | 80 | 90 | 95
PSU | na | Volts | na
@ipmiutil
000e SDR Full 01 39 20 sensnum 30 Board Temp = 1d OK 29.00 degrees C
"""


class HardwareTests(TestCase):
    def setUp(self):
        self.host = Compute.objects.create(name="lab", hostname="192.0.2.1", type=2, login="root", password="forbidden")

    @patch.dict("os.environ", MOLNHEIM_TEMPERATURE_THRESHOLD="75")
    def test_numeric_only(self):
        rows = parse(SAMPLE)
        self.assertEqual(len(rows), 8)
        self.assertEqual(rows[1]["value"], 33.9)
        self.assertEqual(rows[5]["unit"], "RPM")
        self.assertEqual(rows[-1]["name"], "Board Temp")
        self.assertEqual([r["value"] for r in rows if r["alarm"]], [76.5, 83])

    @patch("computes.hardware.subprocess.run")
    def test_opt_in_and_verified_ssh(self, run):
        with patch.dict("os.environ", MOLNHEIM_HARDWARE_HOSTS="other"):
            self.assertEqual(collect(self.host), {})
        run.assert_not_called()
        run.return_value.returncode = 0
        run.return_value.stdout = SAMPLE.encode()
        with patch.dict("os.environ", MOLNHEIM_HARDWARE_HOSTS="lab"):
            self.assertEqual(len(collect(self.host)["readings"]), 8)
            self.host.type = 1
            self.assertEqual(collect(self.host), {})
        run.assert_called_once()
        self.assertIn("StrictHostKeyChecking=yes", run.call_args.args[0])
        self.assertNotIn("forbidden", str(run.call_args))

    @patch("instances.monitoring.alert")
    def test_hardware_faults_are_not_connection_failures(self, alert):
        for _ in range(2):
            record(self.host, {}, {"readings": parse(SAMPLE)})
        alert.assert_called_once()
        self.assertEqual(HostSample.objects.first().temperature, 83)
        record(self.host, {}, {"error": "probe failed"})
        self.assertTrue(HostSample.objects.last().online)
        self.assertEqual(alert.call_count, 2)

    @patch.dict("os.environ", MOLNHEIM_HARDWARE_HOSTS="lab")
    def test_ipmiutil_319(self):
        from django.contrib.auth import get_user_model
        from django.core.management import call_command
        from io import StringIO

        text = """ipmiutil sensor version 3.19
-- BMC version 3.88, IPMI version 2.0
00cd SDR Full 01 01 20 a 01 snum 0d MB_10G Temp = 00 BelowCrit 0.00 degrees C
0153 SDR Full 01 01 20 a 01 snum b1 DIMMA2 Temp = 00 Absent 0.00 na
02a2 SDR Full 01 01 20 a 04 snum 43 FAN3 = 2e OK 4600.00 RPM
SDR IPMI sensor: Power On Hours = 2786 hours
SuperMicro Lan Interface : 02 : Failover
SOL Enable: 01 : enabled
User Access: private-account
"""
        data = {"readings": parse(text), "controller": controller(text)}
        self.assertEqual(len(data["readings"]), 2)
        self.assertEqual(data["readings"][0]["status"], "BelowCrit")
        self.assertNotIn("private-account", str(data))
        self.assertEqual(data["controller"]["Power-on hours"], "2786")
        record(self.host, {}, data)
        out = StringIO()
        call_command("panel_ops", "hosts-hardware", "lab", stdout=out)
        self.assertIn("4600.0 RPM", out.getvalue())
        self.client.force_login(get_user_model().objects.create_superuser("operator", "ops@example.org", "test"))
        page = self.client.get("/", {"host": "all"})
        self.assertContains(page, "BelowCrit")
        self.assertContains(page, "Failover")
        from django.urls import reverse
        from unittest.mock import PropertyMock
        with patch.object(Compute, "status", new_callable=PropertyMock, return_value=False), patch.object(
            Compute, "connection_error", new_callable=PropertyMock, return_value="offline"
        ):
            page = self.client.get(reverse("compute_diagnostics", args=[self.host.pk]))
            self.assertContains(page, "BelowCrit")

    def test_sdr_fru_and_sel(self):
        text = """@ipmitool
CPU Temp | 52 degrees C | ok
MB_10G Temp | 0 degrees C | cr
FAN1 | no reading | ns
FAN3 | 4600 RPM | ok
VBAT | 3.17 Volts | ok
@summary
 Board Mfg : Supermicro
 Board Serial : hidden
Entries : 11
Percent Used : 1%
Overflow : false
Cooling/Fan Fault : true
"""
        self.assertEqual(len(parse(text)), 4)
        self.assertEqual([r["name"] for r in parse(text) if r["alarm"]], ["MB_10G Temp"])
        info = controller(text)
        self.assertEqual(info["SEL entries"], "11")
        self.assertEqual(info["Board manufacturer"], "Supermicro")
        self.assertNotIn("hidden", str(info))
        self.assertEqual(faults(info), ["Cooling fault"])
        self.assertIn("SEL nearly full", faults({"SEL usage": "95%"}))

    def test_controller_inventory_from_remote_script(self):
        import subprocess
        from computes.hardware import REMOTE

        commands = """sensors() { :; }
ipmiutil() { :; }
timeout() { shift; "$@"; }
ipmitool() {
    if [ "$*" = "mc info" ]; then
        cat <<'END'
Device ID                 : 32
Device Revision           : 1
Firmware Revision         : 3.88
IPMI Version              : 2.0
Manufacturer ID           : 10876
Manufacturer Name         : Super Micro Computer Inc.
Product ID                : 2157 (0x086d)
Product Name              : X10SDV-TLN4F
Device Available          : yes
Provides Device SDRs      : no
Additional Device Support :
    Sensor Device
    SDR Repository Device
    SEL Device
    FRU Inventory Device
    IPMB Event Receiver
    IPMB Event Generator
    Chassis Device
Aux Firmware Rev Info     :
    0x00
END
    fi
}
"""
        data = subprocess.run(["sh", "-s"], input=commands + REMOTE, text=True, capture_output=True, check=True)
        info = controller(data.stdout)
        self.assertEqual(info["Model"], "X10SDV-TLN4F")
        self.assertEqual(info["Manufacturer"], "Super Micro Computer Inc.")
        self.assertEqual(info["Product ID"], "2157 (0x086d)")
        self.assertEqual(info["BMC firmware"], "3.88")
        self.assertEqual(info["IPMI"], "2.0")
        self.assertEqual(len(info["Capabilities"].split(", ")), 7)
        self.assertFalse(faults(info))
        self.assertTrue(faults({"BMC available": "no"}))
