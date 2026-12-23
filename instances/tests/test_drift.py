"""What a running VM has otherwise than its saved definition: the comparison, the inventory's colour and the VM page's notification."""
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

from accounts.models import UserInstance
from computes.models import Compute
from instances.models import Instance
from instances.monitoring import sample_guests
from vrtManager.instance.drift import drift
from vrtManager.instance.keep import keep, key_of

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


class KeepTests(SimpleTestCase):
    def kept(self, running, saved, keys=None):
        xml, left = keep(running, saved, keys or [key_of(row) for row in drift(running, saved)])
        self.assertEqual(left, [])
        return xml

    def test_a_device_goes_into_the_definition_without_what_its_start_gave_it(self):
        bare = re.sub(r"<(disk|interface|hostdev).*?</\1>", "", SAVED, flags=re.S)
        self.assertEqual({row[0] for row in drift(RUNNING, bare)}, {"disk", "nic", "hostdev"})
        xml = self.kept(RUNNING, bare)
        self.assertEqual(drift(RUNNING, xml), [])
        for text in ("index=", "backingStore", "alias", "portid", "br0", "vnet3", "<vlan", 'bus="1"'):
            self.assertNotIn(text, xml)
        self.assertIn('<interface type="network">', xml)
        self.assertIn('<cpu mode="host-model"/>', xml)  # what was the same stays as saved

    def test_only_the_chosen_ones_change(self):
        saved = SAVED.replace(">1048576</memory>", ">2097152</memory>").replace("destroy", "restart")
        xml = self.kept(RUNNING, saved, ["event:on_crash"])
        self.assertEqual([row[0] for row in drift(RUNNING, xml)], ["memory"])

    def test_devices_only_the_definition_has_go(self):
        saved = SAVED.replace("</devices>", '<disk type="file" device="disk"><source file="/vm/new.raw"/><target dev="vdb" bus="virtio"/></disk>'
                              '<watchdog model="i6300esb"/></devices>')
        xml = self.kept(RUNNING, saved)
        self.assertNotIn("vdb", xml)
        self.assertNotIn("watchdog", xml)
        self.assertIn("vda", xml)

    def test_a_taken_address_is_left_to_libvirt(self):
        address = '<address type="pci" domain="0x0000" bus="0x05" slot="0x00" function="0x0"/>'
        running = RUNNING.replace("</disk>", address + "</disk>")
        saved = re.sub(r"<disk.*?</disk>", "", SAVED, flags=re.S).replace("</interface>", address + "</interface>")
        self.assertEqual(self.kept(running, saved).count('bus="0x05"'), 1)

    def test_memory_brings_its_numa_cells_and_vcpus_their_topology(self):
        def cpu(cells, cores):
            return f'<cpu mode="host-model"><topology sockets="1" cores="{cores}" threads="1"/><numa><cell id="0" cpus="0-{cores - 1}" memory="{cells}"/></numa></cpu>'

        running = SAVED.replace('type="kvm"', 'type="kvm" id="3"').replace('<cpu mode="host-model"/>', cpu(1048576, 2))
        saved = SAVED.replace(">1048576</memory>", ">2097152</memory>").replace('static">2', 'static">4').replace('<cpu mode="host-model"/>', cpu(2097152, 4))
        self.assertEqual({row[0] for row in drift(running, saved)}, {"memory", "vcpus", "topology"})
        xml = self.kept(running, saved)
        self.assertIn('memory="1048576"', xml)
        self.assertNotIn("2097152", xml)

    def test_boot_order_of_devices_machine_and_firmware(self):
        running = RUNNING.replace('<boot dev="hd"/>', '<loader type="pflash">/fw/CODE.fd</loader><nvram>/nv/a.fd</nvram>').replace(
            "</disk>", '<boot order="2"/></disk>').replace("</interface>", '<boot order="1"/></interface>')
        saved = SAVED.replace("pc-q35-8.2", "pc-q35-9.0")
        self.assertEqual({row[0] for row in drift(running, saved)}, {"boot", "firmware", "machine"})
        xml = self.kept(running, saved)
        self.assertNotIn('<boot dev="hd"/>', xml)
        self.assertEqual(drift(running, xml), [])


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

    def keep(self, changed, **data):
        with patch.object(Instance, "proxy", PropertyMock()) as proxy, patch.object(Instance, "inst_xml", changed):
            proxy.return_value._XMLDesc.return_value = RUNNING
            data.setdefault("seen", Instance.objects.get(pk=self.vm.pk).drift_seen)
            self.client.post(reverse("instances:keep_running", args=[self.vm.pk]), data)
            return proxy.return_value.keep_running

    def test_running_settings_are_saved_as_shown_by_superusers_alone(self):
        changed = SAVED.replace(">1048576</memory>", ">2097152</memory>")
        self.keep(changed, keep=["memory:"]).assert_called_once_with(["memory:"], changed)
        self.keep(changed, keep=[]).assert_not_called()
        self.keep(changed, keep=["vcpus:"]).assert_not_called()  # it does not differ
        self.keep(changed, keep=["memory:"], seen="older").assert_not_called()
        user = get_user_model().objects.create_user("owner")
        UserInstance.objects.create(user=user, instance=self.vm, is_change=True)
        self.client.force_login(user)
        self.keep(changed, keep=["memory:"]).assert_not_called()

    def test_the_section_the_badge_leads_to_has_an_id_of_its_own(self):
        root = Path(settings.BASE_DIR)
        self.assertIn('href="#vm-notifications"', (root / "instances/templates/instance.html").read_text())
        self.assertIn('id="vm-notifications"', (root / "instances/templates/instances/notifications.html").read_text())
        # the panel's own frame around every page: its pop-ups are #notifications
        self.assertFalse([path.name for path in (root / "templates").glob("*.html") if 'id="vm-notifications"' in path.read_text()])

    def test_the_notification_lists_them_and_tells_values_to_administrators(self):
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
            shown[admin] = render_to_string("instances/notifications.html", {
                "instance": Mock(id=1, config_drift=rows), "request": request, "can_fix": admin, "can_see_details": True})
        self.assertIn("/vm/b.qcow2", shown[True])
        self.assertIn('value="disk:vda"', shown[True])
        self.assertIn("Disk vda", shown[False])
        # one click saves them all; the list below the button is to look at, or to clear one
        self.assertLess(shown[True].index('type="submit"'), shown[True].index("<details"))
        self.assertNotIn('type="submit"', shown[False])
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
