"""Fix Settings opens the Optimization section of a VM's settings: each finding with its change,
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
from instances.models import Instance
from instances.remediation import FixSettings, Remediate
from instances.tuning import findings, pressure, signature
from operations.models import Operation
from vrtManager import util
from vrtManager.instance import wvmInstance

UUID = "51515151-4242-5353-6464-757575757575"
XML = """<domain type='kvm'><name>win</name><description>Windows Server</description>
<os><type arch='x86_64' machine='pc-q35-8.2'>hvm</type></os><features><acpi/></features><clock offset='localtime'/>
<on_crash>destroy</on_crash><devices>
<disk type='volume' device='disk'><driver name='qemu' type='qcow2'/><source pool='default' volume='win.qcow2'/>
<target dev='vda' bus='virtio'/></disk>
<disk type='file' device='disk'><source file='/pool/data.qcow2'/><target dev='sda' bus='sata'/>
<address type='drive' controller='0' bus='0' target='0' unit='0'/></disk>
<disk type='block' device='disk'><driver name='qemu' type='raw'/><source dev='/dev/vg/lv'/><target dev='vdc' bus='virtio'/></disk>
<disk type='network' device='disk'><source protocol='rbd' name='p/i'/><target dev='vdd' bus='virtio'/></disk>
<disk type='file' device='cdrom'><source file='/pool/win.iso'/><target dev='sdb' bus='sata'/><readonly/></disk>
<interface type='network'><mac address='52:54:00:00:00:51'/><source network='default'/><model type='e1000'/></interface>
<video><model type='cirrus' vram='16384' heads='1' primary='yes'/></video></devices></domain>"""
READY = ["file:vda", "hyperv", "video", "crash", "agent"]
CHECK = ["eject:sdb", "bus:sda", "nic:52:54:00:00:00:51"]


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


class FixesTestCase(TestCase):
    def setUp(self):
        self.compute = Compute.objects.create(name="fix-host", hostname="192.0.2.51", login="root", password="", type=1)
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
        self.assertRedirects(response, reverse("instances:instance", args=[self.vm.pk]) + "#optimize",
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
        self.assertEqual((tree.findtext("on_crash"), tree.find("devices/panic").get("model")), ("restart", "isa"))
        self.assertTrue(tree.xpath("features/hyperv/vapic") and tree.xpath("clock/timer[@name='hypervclock']"))
        self.assertTrue(tree.xpath("devices/channel/target[@name='org.qemu.guest_agent.0']"))
        # what is left is not a setting: the block and network disks, and the drive the mock did not empty
        self.assertEqual([row[0] for row in findings(self.definition())], ["snapshot-vdc", "snapshot-vdd", "snapshot-sdb"])

    def test_only_the_chosen_change_is_made(self):
        self.use(XML, active=True)
        self.assertEqual(self.apply("crash"), "1 setting fixed. The VM uses it after it is shut down and started again.")
        self.assertEqual({row[0] for row in findings(XML)} - {row[0] for row in findings(self.definition())}, {"on_crash"})

    def test_a_stale_or_unknown_change_is_refused(self):
        for fixes, data in ((["crash"], {"seen": "old"}), (["crash", "bus:vda"], {}), (["delete"], {})):
            with self.subTest(fixes=fixes):
                self.assertIn("review them again", self.apply(*fixes, **data))
        self.assertEqual(self.apply(), "Choose at least one change")
        self.proxy.wvm.defineXML.assert_not_called()
        with self.assertRaisesRegex(util.OperationError, "changed meanwhile"):
            self.proxy.apply_fixes(["crash"], "<domain/>")

    def test_an_acknowledged_finding_is_not_suggested(self):
        self.vm.tuning_ack = {"on_crash": signature(self.vm, "on_crash", "destroy")}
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

    def test_the_optimization_page_links_to_it(self):
        self.assertContains(self.client.get(reverse("tuning")), "<h1", status_code=200)
        self.assertContains(self.client.get(reverse("tuning_review", args=[self.vm.pk])),
                            reverse("instances:instance", args=[self.vm.pk]) + "#optimize")
        with mock.patch.object(Compute, "read_only", True):
            self.assertNotContains(self.client.get(reverse("tuning_review", args=[self.vm.pk])), "#optimize")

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
                  (("on_crash", "destroy"), ("snapshot-vdc", "block"), ("snapshot-vda", "volume"))]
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
