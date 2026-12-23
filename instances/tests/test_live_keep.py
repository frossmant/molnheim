"""Live check of saving a running VM's settings: libvirt takes each, and then finds no difference.
Runs only with TEST_LIBVIRT_HOST set (see vrtManager/tests/livetest.py)."""
import os

from django.contrib.auth import get_user_model
from django.urls import reverse

from computes.models import Compute
from computes.utils import refresh_instance_database
from instances.models import Instance
from instances.tests.test_live_fixes import LiveFixesTestCase as Live
from vrtManager.instance import PERSISTENT_XML
from vrtManager.tests import livetest

P = livetest.PREFIX


class LiveKeepTestCase(Live):
    test_every_change_is_taken_and_snapshots_work_after = None
    test_a_sata_cdrom_drive_goes_at_the_next_start_and_the_vm_gets_spare_slots = None

    def test_running_settings_are_saved(self):
        compute = Compute.objects.create(name="live-keep", details="test", **self.compute_args)
        self.client.force_login(get_user_model().objects.create_superuser("live_admin", "l@example.com", "pw"))
        for name in ("k1.qcow2", "k2.qcow2"):
            self.pool.createXML(f"<volume><name>{P}{name}</name><capacity unit='MiB'>8</capacity><target>"
                                "<format type='qcow2'/></target></volume>", 0)

        def disk(name, dev, bus):
            return (f"<disk type='file' device='disk'><driver name='qemu' type='qcow2' cache='none'/><source "
                    f"file='{livetest.POOL_PATH}/{P}{name}'/><target dev='{dev}' bus='{bus}'/></disk>")

        def definition(memory, vcpu, crash, boot, devices, cpu="", hyperv=""):
            return (f"<domain type='{os.environ.get('TEST_LIBVIRT_DOMAIN', 'kvm')}'><name>{P}keep</name>"
                    f"<memory unit='MiB'>{memory}</memory><vcpu>{vcpu}</vcpu><os><type arch='x86_64' machine='q35'>hvm</type>"
                    f"<boot dev='{boot}'/></os><features><acpi/>{hyperv}</features>{cpu}<on_crash>{crash}</on_crash><devices>{devices}</devices></domain>")

        nic = "<interface type='user'><mac address='52:54:00:00:00:6{}'/><model type='{}'/></interface>"
        agent = "<channel type='unix'><target type='virtio' name='org.qemu.guest_agent.0'/></channel>"
        dom = self.conn.defineXML(definition(
            128, 2, "destroy", "hd", disk("k1.qcow2", "vda", "virtio") + disk("k2.qcow2", "sda", "sata") + nic.format(1, "virtio")
            + agent + "<graphics type='vnc' autoport='yes' passwd='sesame'/><video><model type='virtio'/></video><rng model='virtio'>"
            "<backend model='random'>/dev/urandom</backend></rng>", "<cpu mode='custom'><model>qemu64</model></cpu>",
            "<hyperv><relaxed state='on'/></hyperv>"))
        self.addCleanup(dom.undefine)
        dom.create()
        self.addCleanup(lambda: dom.isActive() and dom.destroy())
        uuid = f"<uuid>{dom.UUIDString()}</uuid>"
        # the next start: other values of everything, devices gone, and one the running VM lacks
        self.conn.defineXML(definition(
            64, 1, "restart", "network", nic.format(2, "e1000") + "<video><model type='vga'/></video><watchdog model='i6300esb' action='reset'/>",
            "<cpu mode='custom'><model>qemu32</model></cpu>").replace("</name>", "</name>" + uuid))
        refresh_instance_database(compute)
        vm = Instance.objects.get(name=P + "keep")
        rows = {row["key"] for row in vm.config_drift}
        self.assertLessEqual({"memory:", "vcpus:", "cpu:", "boot:", "hyperv:", "event:on_crash", "video:", "disk:vda", "disk:sda",
                              "nic:52:54:00:00:00:61", "nic:52:54:00:00:00:62", "channel:org.qemu.guest_agent.0", "graphics:vnc",
                              "device:rng virtio", "device:watchdog i6300esb"}, rows)
        url = reverse("instances:keep_running", args=[vm.pk])
        # one by one, the others stay
        response = self.client.post(url, {"keep": ["memory:"], "seen": vm.drift_seen}, follow=True)
        self.assertContains(response, "1 running setting saved")
        vm = Instance.objects.get(pk=vm.pk)
        self.assertEqual({row["key"] for row in vm.config_drift}, rows - {"memory:"})
        response = self.client.post(url, {"keep": sorted(rows - {"memory:"}), "seen": vm.drift_seen}, follow=True)
        self.assertContains(response, "running settings saved")
        vm = Instance.objects.get(pk=vm.pk)
        self.assertEqual(vm.config_drift, [])
        self.assertFalse(vm.config_differs)
        self.assertIn("passwd='sesame'", dom.XMLDesc(PERSISTENT_XML))
        self.assertNotIn("alias", dom.XMLDesc(PERSISTENT_XML))
        # and it starts with them
        dom.destroy()
        dom.create()
        self.assertEqual(Instance.objects.get(pk=vm.pk).config_drift, [])
