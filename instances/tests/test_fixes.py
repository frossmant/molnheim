"""Fix Settings opens a dialog on the VM overview: each finding with its change,
already chosen unless the guest must be ready for it; Apply makes them in one save."""

import time
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse
from lxml import etree

from appsettings.models import AppSettings
from computes.models import Compute
from instances.fixes import seen
from instances.models import Instance, SavedConfig
from instances.remediation import FixSettings, Remediate
from instances.rules import open_listener
from instances.tests.findings import advised, findings, pressure
from instances.tuning import signature
from operations.models import Operation
from vrtManager import util
from vrtManager.instance import wvmInstance

UUID = "51515151-4242-5353-6464-757575757575"
XML = """<domain type='kvm'><name>win</name><description>Windows Server</description>
<os><type arch='x86_64' machine='pc-q35-8.2'>hvm</type></os><features><acpi/></features><clock offset='localtime'/>
<on_crash>restart</on_crash><devices>
<disk type='volume' device='disk'><driver name='qemu' type='qcow2'/><source pool='default' volume='win.qcow2'/>
<target dev='vda' bus='virtio'/></disk>
<disk type='file' device='disk'><source file='/pool/data.qcow2'/><target dev='sda' bus='sata'/>
<address type='drive' controller='0' bus='0' target='0' unit='0'/></disk>
<disk type='block' device='disk'><driver name='qemu' type='raw'/><source dev='/dev/vg/lv'/><target dev='vdc' bus='virtio'/></disk>
<disk type='network' device='disk'><source protocol='rbd' name='p/i'/><target dev='vdd' bus='virtio'/></disk>
<disk type='file' device='cdrom'><source file='/pool/win.iso'/><target dev='sdb' bus='sata'/><readonly/></disk>
<interface type='network'><mac address='52:54:00:00:00:51'/><source network='default'/><model type='e1000'/></interface>
<video><model type='cirrus' vram='16384' heads='1' primary='yes'/></video></devices></domain>"""
READY = ["file:vda", "hyperv", "video", "agent"]
CHECK = ["crash", "eject:sdb", "bus:sda", "nic:52:54:00:00:00:51"]


def proxy_of(xml, active=False):
    """A wvmInstance whose definition is xml; defineXML's argument is what the next read gives."""
    proxy = wvmInstance.__new__(wvmInstance)
    proxy._read_cache = None
    proxy.instance = dom = mock.Mock()
    dom.isActive.return_value = active
    dom.isPersistent.return_value = True
    dom.info.return_value = [1 if active else 5, 0, 0, 1, 0]
    dom.hasManagedSaveImage.return_value = 0
    state = {"xml": xml}
    dom.XMLDesc.side_effect = lambda flags: state["xml"]
    proxy.wvm = mock.Mock()
    proxy.wvm.defineXML.side_effect = lambda new: state.update(xml=new)
    pool = mock.Mock()
    pool.info.return_value = [2, 100 << 30, 60 << 30, 40 << 30]
    pool.storageVolLookupByName.side_effect = lambda name: mock.Mock(**{"path.return_value": f"/pool/{name}"})
    proxy.file_pools = lambda: {"default": (pool, "/pool")}
    proxy._volume_details = lambda path: ("lv", 10 << 30, 10 << 30, "vg")
    dom.blockInfo.return_value = [5 << 30, 1 << 30, 1 << 30]
    proxy.get_video_models = lambda arch, machine: ["vga", "cirrus", "virtio"]
    proxy.get_panic_model = lambda arch, machine: "isa"
    proxy.umount_iso = mock.Mock()
    return proxy


PORT = "7ce09dd9-aed7-4024-8b35-38e974e51b9c"
OLD = f"""<domain type='kvm'><name>win</name><vcpu>2</vcpu><memory>2097152</memory>
<os><type arch='x86_64' machine='pc-i440fx-10.0'>hvm</type></os>
<cpu mode='host-passthrough' check='none' migratable='on'><cache mode='passthrough'/><feature policy='require' name='avx'/></cpu><devices>
<disk type='file' device='disk'><source file='/pool/a.qcow2'/><target dev='vda' bus='virtio'/>
<address type='pci' domain='0x0000' bus='0x00' slot='0x07' function='0x0'/></disk>
<disk type='file' device='cdrom'><target dev='hda' bus='ide'/><readonly/>
<address type='drive' controller='0' bus='0' target='0' unit='0'/></disk>
<controller type='usb' index='0' model='piix3-uhci'><address type='pci' slot='0x01' function='0x2'/></controller>
<controller type='pci' index='0' model='pci-root'/><controller type='ide' index='0'><address type='pci' slot='0x01' function='0x1'/></controller>
<hostdev mode='subsystem' type='pci'><source><address domain='0x0000' bus='0x03' slot='0x00' function='0x0'/></source>
<address type='pci' slot='0x09' function='0x0'/></hostdev>
<interface type='bridge'><mac address='52:54:00:00:00:51'/><virtualport type='openvswitch'><parameters interfaceid='{PORT}'/></virtualport>
<model type='virtio'/></interface>
<channel type='unix'><target type='virtio' name='org.qemu.guest_agent.0'/></channel></devices></domain>"""


class FixesTestCase(TestCase):
    def setUp(self):
        self.compute = Compute.objects.create(name="fix-host", hostname="192.0.2.51", login="root", type=2)
        self.vm = Instance.objects.create(compute=self.compute, name="win", uuid=UUID)
        self.client.force_login(get_user_model().objects.create_superuser("fix_admin", "a@example.com", "pw"))
        self.use(XML)
        self.url = reverse("instances:suggested_fixes", args=[self.vm.pk])

    def use(self, xml, active=False):
        self.proxy = proxy_of(xml, active)
        patcher = mock.patch.object(Instance, "proxy", new=self.proxy)
        patcher.start()
        self.addCleanup(patcher.stop)

    def definition(self):
        return self.proxy.instance.XMLDesc(0)

    def apply(self, *fixes, **data):
        response = self.client.post(reverse("instances:apply_fixes", args=[self.vm.pk]),
                                    {"fix": fixes, "seen": seen(self.definition()), **data})
        self.assertRedirects(response, reverse("instances:instance", args=[self.vm.pk]) + "#overview",
                             fetch_redirect_response=False)
        return [str(m) for m in get_messages(response.wsgi_request)][-1]

    def test_what_is_safe_is_already_chosen(self):
        page = etree.HTML(self.client.get(self.url).content.decode())
        self.assertCountEqual(page.xpath("//input[@name='fix'][@checked]/@value"), READY)
        self.assertCountEqual(page.xpath("//input[@name='fix'][not(@checked)]/@value"), CHECK)
        # a disk on a block device is copied by the Move disk job, into the pool with room for it
        move, = page.xpath("//form[contains(@action, 'move_disk')]")
        self.assertEqual(move.xpath(".//input[@name='dev']/@value"), ["vdc"])
        self.assertEqual(move.xpath(".//option/@value"), ["default"])
        self.assertIn("vdd", "".join(page.xpath("//ul//strong/text()")))  # by hand

    def test_apply_makes_the_chosen_changes_in_one_save(self):
        self.assertEqual(self.apply(*READY, *CHECK), "8 settings fixed.")
        self.proxy.wvm.defineXML.assert_called_once()
        self.proxy.umount_iso.assert_called_once_with("sdb")
        tree = etree.fromstring(self.definition())
        disk = tree.xpath("devices/disk[target/@dev='vda']")[0]
        self.assertEqual((disk.get("type"), dict(disk.find("source").attrib)), ("file", {"file": "/pool/win.qcow2"}))
        moved = tree.xpath("devices/disk[source/@file='/pool/data.qcow2']")[0]
        self.assertEqual(dict(moved.find("target").attrib), {"dev": "vdb", "bus": "virtio"})
        self.assertIsNone(moved.find("address"))
        self.assertEqual(tree.xpath("devices/interface/model/@type"), ["virtio"])
        self.assertEqual(dict(tree.find("devices/video/model").attrib), {"type": "vga", "heads": "1", "primary": "yes"})
        self.assertEqual(tree.findtext("on_crash"), "destroy")
        self.assertTrue(tree.xpath("features/hyperv/vapic") and tree.xpath("clock/timer[@name='hypervclock']"))
        self.assertTrue(tree.xpath("devices/channel/target[@name='org.qemu.guest_agent.0']"))
        # what is left is not a setting: the block and network disks, and the drive the mock did not empty
        self.assertEqual([row[0] for row in findings(self.definition())], ["snapshot-vdc", "snapshot-vdd", "snapshot-sdb"])

    def test_only_the_chosen_change_is_made(self):
        self.use(XML, active=True)
        self.assertEqual(self.apply("crash"), "1 setting fixed. The VM uses it after it is shut down and started again.")
        self.assertEqual({row[0] for row in findings(XML)} - {row[0] for row in findings(self.definition())}, {"on_crash"})

    def advise(self):
        """The VM with everything the Health page only advises about: {key: signature}."""
        other = Instance.objects.create(compute=self.compute, name="other", uuid=UUID.replace("5", "6"))
        SavedConfig.objects.create(instance=other, xml=OLD, digest="x")
        self.use(OLD)
        self.proxy.get_all_machine_types = lambda arch: ["pc", "pc-i440fx-10.0", "q35", "pc-q35-10.0"]
        self.proxy.cpu_options = lambda tree: {"current": "host-passthrough", "choices": ["host-model", "host-passthrough"]}
        return {key: signature(self.vm, key, value) for key, value, *_rest in advised(self.vm)}

    def test_what_is_advised_has_a_change_too(self):
        found = self.advise()
        self.assertEqual([key.split(" ID ")[0] for key in found],
                         ["i440FX", "Required CPU features", "Host-specific CPU", "Shared Open vSwitch interface"])
        review = self.client.get(reverse("tuning_review", args=[self.vm.pk]))
        changes = []
        for sign in found.values():
            self.assertContains(review, f"{self.url}?finding={sign}")
            page = etree.HTML(self.client.get(self.url, {"finding": sign}).content.decode())
            changes += page.xpath("//input[@name='fix'][@checked]/@value")
        self.assertEqual(changes, ["q35", "features", "cpu", f"port:{PORT}"])
        # the machine type is changed one VM at a time
        self.assertEqual(len(etree.HTML(review.content.decode()).xpath("//input[@name='finding']")), 3)
        # it is advice: the VM's own page does not count it
        self.assertNotContains(self.client.get(self.url), 'name="fix"')
        self.assertEqual(self.apply(*changes), "4 settings fixed.")
        tree = etree.fromstring(self.definition())
        self.assertEqual(tree.find("os/type").get("machine"), "pc-q35-10.0")
        self.assertEqual(dict(tree.find("cpu").attrib), {"mode": "host-model"})
        self.assertIsNone(tree.find("cpu/cache"))
        self.assertEqual(tree.find("cpu/feature").get("policy"), "optional")
        self.assertNotIn(PORT, self.definition())
        self.assertFalse(tree.xpath("devices/*/address"))
        self.assertEqual(tree.find("devices/hostdev/source/address").get("bus"), "0x03")  # the host's place of it stays
        self.assertEqual(tree.xpath("devices/disk[@device='cdrom']/target/@bus"), ["sata"])
        self.assertEqual(tree.xpath("devices/controller[@type='usb']/@model"), ["qemu-xhci"])
        self.assertFalse(tree.xpath("devices/controller[@type='ide']|devices/controller[@model='pci-root']"))
        self.assertEqual(tree.xpath("devices/controller/@model")[1], "pcie-root")

    def test_advice_chosen_for_many_vms_is_a_job_of_each(self):
        sign = self.advise()["Required CPU features"]
        op = Operation(params={"instance": self.vm.pk, "findings": [sign]}, intent={"compute": self.compute.pk, "uuid": UUID})
        FixSettings().run(op, mock.Mock())
        self.assertIn("policy=\"optional\"", self.definition())
        self.assertIn("pc-i440fx-10.0", self.definition())

    def test_an_agent_that_does_not_answer_says_how_to_start_it(self):
        self.advise()
        self.vm.agent_issue = "disconnected"
        self.vm.save(update_fields=["agent_issue"])
        with mock.patch.object(Instance, "note_warnings"):
            self.assertContains(self.client.get(reverse("tuning_review", args=[self.vm.pk])), "How to fix")
        page = self.client.get(self.url, {"finding": signature(self.vm, "agent-offline", "disconnected")})
        self.assertContains(page, "zypper install qemu-guest-agent")

    def test_a_console_open_to_the_network_is_closed(self):
        found = "<graphics type='vnc' port='-1' autoport='yes' listen='0.0.0.0' passwd='x'><listen type='address' address='0.0.0.0'/></graphics>"
        self.use(OLD.replace("</devices>", found + "</devices>"))
        sign = signature(self.vm, "console-open", "open")
        self.assertContains(self.client.get(self.url, {"finding": sign}), 'value="listen"')
        self.assertIn("1 setting fixed", self.apply("listen", finding=[sign]))
        graphics = etree.fromstring(self.definition()).find("devices/graphics")
        self.assertEqual((graphics.get("listen"), graphics.get("passwd"), [listen.get("address") for listen in graphics]), ("127.0.0.1", "x", ["127.0.0.1"]))
        self.assertNotIn("console-open", [row[0] for row in advised(self.vm)])
        for xml, is_open in (("<graphics type='vnc'/>", False), ("<graphics><listen type='socket' socket='/x'/></graphics>", False), ("<graphics listen='192.0.2.1'/>", True),
                             ("<graphics><listen type='network' network='n'/></graphics>", True), ("<graphics listen='::1'/>", False)):
            self.assertEqual(open_listener(etree.fromstring(xml)), is_open, xml)

    def test_a_stale_or_unknown_change_is_refused(self):
        for fixes, data in ((["crash"], {"seen": "old"}), (["crash", "bus:vda"], {}), (["delete"], {})):
            with self.subTest(fixes=fixes):
                self.assertIn("review them again", self.apply(*fixes, **data))
        self.assertEqual(self.apply(), "Choose at least one change")
        self.proxy.wvm.defineXML.assert_not_called()
        with self.assertRaisesRegex(util.OperationError, "changed meanwhile"):
            self.proxy.apply_fixes(["crash"], "<domain/>")

    def test_an_acknowledged_finding_is_not_suggested(self):
        self.vm.tuning_ack = {"on_crash": signature(self.vm, "on_crash", "restart")}
        self.vm.save(update_fields=["tuning_ack"])
        self.assertNotContains(self.client.get(self.url), 'value="crash"')

    def test_no_room_and_a_backup_pool_offer_no_move(self):
        from vmbackups.models import BackupTarget, BackupTargetPool

        BackupTargetPool.objects.create(target=BackupTarget.objects.create(name="t"), compute=self.compute, pool="default",
                                        pool_uuid=UUID)
        page = self.client.get(self.url)
        self.assertNotContains(page, "Move disk")
        self.assertContains(page, "No storage pool of disk files")

    def test_only_superusers_change_a_writable_host(self):
        apply = reverse("instances:apply_fixes", args=[self.vm.pk])
        with mock.patch.object(Compute, "read_only", True):
            self.assertEqual(self.client.get(self.url).status_code, 403)
            self.assertEqual(self.client.post(apply, {"fix": "crash"}).status_code, 403)
        self.client.force_login(get_user_model().objects.create_user("fix_user"))
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(apply, {"fix": "crash"}).status_code, 403)

    def test_optimization_offers_only_one_fix_action(self):
        url = reverse("tuning_review", args=[self.vm.pk])
        page = self.client.get(url)
        self.assertContains(page, "data-remediate=")
        self.assertNotContains(page, "#optimize")
        with mock.patch.object(Compute, "read_only", True):
            self.assertNotContains(self.client.get(url), "data-remediate=")

    def finding(self, key):
        value = next(row[1] for row in (*findings(self.definition()), *pressure(self.vm.tuning_samples)) if row[0] == key)
        return signature(self.vm, key, value)

    def test_remediate_opens_the_change_of_one_finding_chosen(self):
        review = self.client.get(reverse("tuning_review", args=[self.vm.pk]))
        for row in findings(XML):
            self.assertContains(review, f"{self.url}?finding={self.finding(row[0])}")
        page = etree.HTML(self.client.get(self.url, {"finding": self.finding("disk-sda")}).content.decode())
        self.assertEqual(page.xpath("//input[@name='fix'][@checked]/@value"), ["bus:sda"])
        self.assertFalse(page.xpath("//form[contains(@action, 'move_disk')]"))

    def test_a_disk_no_pool_has_is_copied_while_the_vm_runs(self):
        self.use(XML, active=True)
        page = etree.HTML(self.client.get(self.url).content.decode())
        self.assertEqual(page.xpath("//input[@name='dev']/@value"), ["vdc", "vdd"])

    def busy(self, cores=2, free=5):
        now = int(time.time())
        self.vm.tuning_samples = [[now - 300 * n, (4 - n) * cores * 295 * 10**9, cores, free] for n in (3, 2, 1, 0)]
        self.vm.save(update_fields=["tuning_samples"])

    def test_a_vm_short_of_cpu_and_memory_gets_more(self):
        self.use(XML.replace("<on_crash>", "<memory unit='KiB'>2097152</memory><currentMemory unit='KiB'>1048576</currentMemory>"
                             "<vcpu current='1'>2</vcpu><cpu><topology sockets='1' cores='1' threads='2'/></cpu><on_crash>"))
        self.busy()
        self.proxy.host_info = ["x86_64", 65536, 16, 2400, 1, 1, 8, 2]
        page = etree.HTML(self.client.get(self.url, {"finding": self.finding("CPU")}).content.decode())
        self.assertEqual(page.xpath("//input[@name='amount-vcpu']/@value"), ["4"])  # the topology has 2 threads a core
        self.assertEqual(self.apply("vcpu", "memory", **{"amount-vcpu": "6"}), "2 settings fixed.")
        tree = etree.fromstring(self.definition())
        self.assertEqual((tree.findtext("vcpu"), tree.find("cpu/topology").get("cores")), ("6", "3"))
        self.assertEqual((tree.findtext("memory"), tree.findtext("currentMemory")), ("3145728", "3145728"))
        self.assertContains(self.client.get(self.url, {"finding": self.finding("CPU")}), "from its next start on")
        self.assertIn("Enter a number from", self.apply("memory", **{"amount-memory": "9999999"}))

    def test_many_findings_are_fixed_in_jobs_the_disks_first(self):
        AppSettings.objects.filter(key="WORKER_CONCURRENCY").update(value="4")
        self.use(XML, active=True)
        chosen = [f"{self.vm.pk}|{self.finding(key)}|{value}" for key, value in
                  (("on_crash", "restart"), ("snapshot-vdc", "block"), ("snapshot-vda", "volume"))]
        self.client.post(reverse("tuning_remediate"), {"finding": [*chosen, "999|x|y", "junk"], "submission_key": "key-remediate1"})
        op = Operation.objects.get(kind="instances.remediate")
        self.assertEqual(op.params["items"], [[self.vm.pk, [self.finding("snapshot-vdc")]], [self.vm.pk, [self.finding("snapshot-vda")]],
                                              [self.vm.pk, [self.finding("on_crash")]]])
        with mock.patch("instances.remediation.jobs.submit") as submit:
            for index, item in enumerate(op.params["items"]):
                Remediate().start(op, tuple(item), index)
        self.assertEqual([call.args[0] for call in submit.call_args_list], ["disk.move", "instance.fix_settings", "instance.fix_settings"])
        self.assertEqual(submit.call_args_list[0].args[2], {"instance": self.vm.pk, "dev": "vdc", "pool": "default"})
        job = Operation(params={"instance": self.vm.pk, "findings": [self.finding("snapshot-vda")]}, intent={"compute": self.compute.pk})
        FixSettings().run(job, mock.Mock())
        self.assertIn("/pool/win.qcow2", self.definition())
        self.assertIsNone(Remediate().start(op, tuple(op.params["items"][1]), 1))  # fixed already

    def test_an_emulated_cpu_gets_no_hyperv(self):
        self.assertNotIn("Windows", [row[0] for row in findings(XML.replace("type='kvm'", "type='qemu'"))])
