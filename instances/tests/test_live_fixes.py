# Modified for Molnheim.
"""Live check of Fix Settings: libvirt takes every change, and a disk named by its volume then takes
external snapshots. Runs only with TEST_LIBVIRT_HOST set (see vrtManager/tests/livetest.py)."""

import os
import unittest

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from lxml import etree

from computes.models import Compute
from computes.utils import refresh_instance_database
from instances.fixes import seen
from instances.models import Instance
from vrtManager.connection import connection_manager
from vrtManager.tests import livetest

P = livetest.PREFIX


class LiveFixesTestCase(TestCase):
    @classmethod
    def setUpClass(cls):
        if not livetest.enabled():
            raise unittest.SkipTest("Set TEST_LIBVIRT_HOST to run the live libvirt tests")
        cls.compute_args = dict(
            hostname=os.environ["TEST_LIBVIRT_HOST"],
            login=os.environ.get("TEST_LIBVIRT_LOGIN", ""),
            password=os.environ.get("TEST_LIBVIRT_PASSWORD", ""),
            type=int(os.environ.get("TEST_LIBVIRT_TYPE", 4)),
        )
        cls.conn = connection_manager.get_connection(*cls.compute_args.values())
        livetest.cleanup(cls.conn)
        cls.pool = livetest.ensure_pool(cls.conn)
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        try:
            livetest.remove_pool(cls.conn)
        finally:
            super().tearDownClass()

    def test_every_change_is_taken_and_snapshots_work_after(self):
        compute = Compute.objects.create(name="live-fixes", details="test", **self.compute_args)
        self.client.force_login(get_user_model().objects.create_superuser("live_admin", "l@example.com", "pw"))
        for name in ("a.qcow2", "b.qcow2", "c.iso"):
            self.pool.createXML(f"<volume><name>{P}{name}</name><capacity unit='MiB'>8</capacity><target>"
                                f"<format type='{'raw' if name == 'c.iso' else 'qcow2'}'/></target></volume>", 0)
        dom = self.conn.defineXML(
            f"<domain type='{os.environ.get('TEST_LIBVIRT_DOMAIN', 'kvm')}'><name>{P}fixes</name>"
            "<description>windows</description><memory unit='MiB'>64</memory><vcpu>1</vcpu>"
            "<os><type arch='x86_64' machine='q35'>hvm</type></os><features><acpi/></features><on_crash>destroy</on_crash><devices>"
            f"<disk type='volume' device='disk'><driver name='qemu' type='qcow2'/><source pool='{livetest.POOL}' volume='{P}a.qcow2'/>"
            "<target dev='vda' bus='virtio'/></disk>"
            f"<disk type='file' device='disk'><driver name='qemu' type='qcow2'/><source file='{livetest.POOL_PATH}/{P}b.qcow2'/>"
            "<target dev='sda' bus='sata'/></disk>"
            f"<disk type='file' device='cdrom'><driver name='qemu' type='raw'/><source file='{livetest.POOL_PATH}/{P}c.iso'/>"
            "<target dev='sdb' bus='sata'/><readonly/></disk>"
            "<interface type='user'><mac address='52:54:00:00:00:51'/><model type='e1000'/></interface>"
            "<video><model type='cirrus'/></video></devices></domain>")
        dom.create()
        refresh_instance_database(compute)
        vm = Instance.objects.get(name=P + "fixes")
        self.assertIn("vda", vm.snapshot_warning)
        self.assertFalse(vm.snapshot_fixed_next_start)
        page = etree.HTML(self.client.get(reverse("instances:suggested_fixes", args=[vm.pk])).content.decode())
        fixes = page.xpath("//input[@name='fix']/@value")
        self.assertLessEqual({"file:vda", "bus:sda", "eject:sdb", "nic:52:54:00:00:00:51", "video", "crash", "agent"}, set(fixes))
        response = self.client.post(reverse("instances:apply_fixes", args=[vm.pk]), {"fix": fixes, "seen": seen(vm.inst_xml)},
                                    follow=True)
        self.assertContains(response, "settings fixed")
        self.assertContains(response, "This is fixed")  # the running VM keeps its disks until it starts again
        self.assertContains(self.client.get(reverse("instances:suggested_fixes", args=[vm.pk])), "Nothing to fix.")
        dom.destroy()
        dom.create()
        vm = Instance.objects.get(pk=vm.pk)
        self.assertEqual(vm.snapshot_warning, "")
        vm.proxy.create_external_snapshot("after-fix", free_min_gib=0)
        self.assertEqual(dom.snapshotListNames(0), ["after-fix"])
