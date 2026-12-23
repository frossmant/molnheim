"""What a running VM has otherwise than its saved definition: the comparison, the inventory's colour and the overview's warning."""
import re
import subprocess
from pathlib import Path
from shutil import which
from unittest import skipUnless
from unittest.mock import Mock, PropertyMock, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse
from libvirt import VIR_DOMAIN_XML_INACTIVE

from computes.models import Compute
from instances.models import Instance
from instances.monitoring import sample_guests
from vrtManager.instance.drift import drift

SAVED = """<domain type="kvm"><memory unit="KiB">1048576</memory><currentMemory unit="KiB">1048576</currentMemory>
<vcpu placement="static">2</vcpu><os><type machine="pc-q35-8.2">hvm</type><boot dev="hd"/></os><cpu mode="host-model"/>
<on_crash>destroy</on_crash><devices>
<disk type="file" device="disk"><driver name="qemu" type="qcow2"/><source file="/vm/a.qcow2"/><target dev="vda" bus="virtio"/></disk>
<interface type="network"><mac address="52:54:00:00:00:01"/><source network="lan" portgroup="web"/><model type="virtio"/></interface>
<hostdev mode="subsystem" type="usb"><source><vendor id="0x1234"/><product id="0xabcd"/></source></hostdev>
<graphics type="vnc" port="-1" autoport="yes"/></devices></domain>"""
# the same VM running: what libvirt gives it at its start is no difference
RUNNING = (SAVED.replace('<domain type="kvm">', '<domain type="kvm" id="7">').replace('<cpu mode="host-model"/>',
           '<cpu mode="custom" match="exact" check="full"><model fallback="forbid">Skylake-Server</model></cpu>')
           .replace('>1048576</currentMemory>', '>900000</currentMemory>')
           .replace('<source file="/vm/a.qcow2"/>', '<source file="/vm/a.qcow2" index="1"/><backingStore/><alias name="virtio-disk0"/>')
           .replace('<interface type="network">', '<interface type="bridge">').replace(
               '<source network="lan" portgroup="web"/>',
               '<source network="lan" portgroup="web" portid="x" bridge="br0"/><vlan><tag id="7"/></vlan><target dev="vnet3"/>')
           .replace('<product id="0xabcd"/>', '<product id="0xabcd"/><address bus="1" device="4"/>')
           .replace('port="-1" autoport="yes"', 'port="5903" autoport="yes" listen="127.0.0.1"'))


class CompareTests(SimpleTestCase):
    def test_what_a_start_fills_in_is_no_difference(self):
        self.assertEqual(drift(RUNNING, SAVED), [])

    def test_changed_settings_are_told(self):
        for old, new, row in (
            (">1048576</memory>", ">2097152</memory>", ("memory", "", "1024 MiB", "2048 MiB")),
            ('placement="static">2', 'placement="static" current="2">4', ("vcpus", "", "2 / 2", "2 / 4")),
            ("<on_crash>destroy", "<on_crash>restart", ("event", "on_crash", "destroy", "restart")),
            ('<cpu mode="host-model"/>', '<cpu mode="custom"><model>EPYC</model></cpu>', ("cpu", "", "Skylake-Server", "EPYC")),
            ('network="lan"', 'network="dmz"', ("nic", "52:54:00:00:00:01", "lan · web · virtio", "dmz · web · virtio")),
            ('<boot dev="hd"/>', '<boot dev="network"/>', ("boot", "", "hd", "network")),
            ('id="0xabcd"', 'id="0x0001"', ("hostdev", "USB 0x1234:0x0001", None, "+")),
            ("</devices>", '<channel type="unix"><target type="virtio" name="org.qemu.guest_agent.0"/></channel></devices>',
             ("channel", "org.qemu.guest_agent.0", None, "+")),
            ("</devices>", '<watchdog model="i6300esb"/></devices>', ("device", "watchdog i6300esb", None, "+")),
        ):
            with self.subTest(new=new):
                self.assertIn(old, SAVED)
                self.assertIn(row, drift(RUNNING, SAVED.replace(old, new)))
        gone = re.sub(r"<disk.*?</disk>", "", SAVED, flags=re.S)
        self.assertEqual(drift(RUNNING, gone), [("disk", "vda", "/vm/a.qcow2 · virtio · type=qcow2", None)])


class ShownTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("operator"))
        self.host = Compute.objects.create(name="a", hostname="192.0.2.1", type=4)
        self.vm = Instance.objects.create(name="web", compute=self.host, uuid="web-uuid")

    def sampled(self, running, saved):
        domain = Mock()
        domain.UUIDString.return_value = self.vm.uuid
        domain.XMLDesc.side_effect = lambda flags: saved if flags & VIR_DOMAIN_XML_INACTIVE else running
        self.host.connection = Mock()
        self.host.connection.getAllDomainStats.return_value = [(domain, {})]
        sample_guests(self.host)
        with patch("instances.views.utils.vm_states", return_value={}):
            return self.client.get(reverse("instances:states"), {"inventory": 1}).json()["differs"]

    def test_the_inventory_is_told_of_running_vms_alone(self):
        changed = SAVED.replace(">1048576</memory>", ">2097152</memory>")
        self.assertEqual(self.sampled(RUNNING, changed), [f"{self.host.pk}:web-uuid"])
        self.assertEqual(self.sampled(RUNNING, SAVED), [])
        self.assertEqual(self.sampled(RUNNING, changed), [f"{self.host.pk}:web-uuid"])
        self.assertEqual(self.sampled(changed, changed), [])  # shut off: its definition is all there is

    def test_a_start_from_the_panel_clears_it_at_once(self):
        Instance.objects.filter(pk=self.vm.pk).update(config_differs=True)
        with patch.object(Instance, "proxy", PropertyMock()) as proxy, patch.object(Compute, "refuse_start"):
            proxy.return_value.start.return_value = 0
            self.client.post(reverse("instances:poweron", args=[self.vm.pk]))
        self.vm.refresh_from_db()
        self.assertFalse(self.vm.config_differs)

    def test_the_overview_lists_them_and_tells_values_to_administrators(self):
        changed = SAVED.replace("/vm/a.qcow2", "/vm/b.qcow2")
        with patch.object(Instance, "proxy", PropertyMock()) as proxy, patch.object(Instance, "inst_xml", changed):
            proxy.return_value._XMLDesc.return_value = RUNNING
            self.vm.note_drift()
            rows = self.vm.config_drift
        self.assertEqual([row["label"] for row in rows], ["Disk vda"])
        self.vm.refresh_from_db()
        self.assertTrue(self.vm.config_differs)
        request = RequestFactory().get("/")
        shown = {}
        for admin in (True, False):
            request.user = Mock(is_superuser=admin)
            with patch("django.template.loader_tags.IncludeNode.render", return_value=""):
                shown[admin] = render_to_string("instances/overview_tab.html", {"instance": Mock(
                    config_drift=rows, networks=[], disks=[]), "request": request})
        self.assertIn("/vm/b.qcow2", shown[True])
        self.assertIn("Disk vda", shown[False])
        self.assertNotIn("/vm/", shown[False])


@skipUnless(which("node"), "node is not installed")
class TreeColourTests(SimpleTestCase):
    def test_only_a_running_or_paused_vm_turns_amber(self):
        source = (Path(settings.BASE_DIR) / "static/js/fleet_tree.js").read_text()
        rule = re.search(r"if \((\[1, 3\]\.includes\(state\).*)\) \{", source).group(1)
        script = f"""
            const link = {{dataset: {{host: '1', uuid: 'u'}}}};
            const says = (state, differs, page) => !!({rule});
            console.log(JSON.stringify([says(1, ['1:u']), says(3, ['1:u']), says(5, ['1:u']), says(1, []),
                                        says(1, ['1:u'], {{differs: ''}}), says(1, [], {{differs: '1'}}), says(1, ['1:u'], {{}})]));"""
        out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True).stdout
        self.assertEqual(out.strip(), "[true,true,false,false,false,true,true]")
