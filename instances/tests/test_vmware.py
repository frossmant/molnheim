"""A VM made from an export of VMware: what the host reads and converts, with its own script on real images, and what the job and the page make of it."""
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from libvirt import VIR_ERR_NO_DOMAIN, libvirtError

from computes.models import Cluster, Compute
from instances import vmware
from instances.jobs import CreateInstance, _new_disks
from operations.jobs import Cancelled
from vrtManager.util import OperationError

OVF = """<?xml version="1.0"?>
<Envelope xmlns="http://schemas.dmtf.org/ovf/envelope/1" xmlns:ovf="http://schemas.dmtf.org/ovf/envelope/1"
 xmlns:rasd="http://schemas.dmtf.org/wbem/wscim/1/cim-schema/2/CIM_ResourceAllocationSettingData" xmlns:vmw="http://www.vmware.com/schema/ovf">
<References><File ovf:href="d2.vmdk" ovf:id="file2"/><File ovf:href="d1.vmdk" ovf:id="file1"/></References>
<DiskSection><Disk ovf:diskId="vmdisk2" ovf:fileRef="file2"/><Disk ovf:diskId="vmdisk1" ovf:fileRef="file1"/></DiskSection>
<VirtualSystem ovf:id="vm"><Name>web 01 (old)</Name><OperatingSystemSection ovf:id="1" vmw:osType="sles15_64Guest"/><VirtualHardwareSection>
<Item><rasd:ResourceType>3</rasd:ResourceType><rasd:VirtualQuantity>4</rasd:VirtualQuantity></Item>
<Item><rasd:AllocationUnits>byte * 2^20</rasd:AllocationUnits><rasd:ResourceType>4</rasd:ResourceType><rasd:VirtualQuantity>6144</rasd:VirtualQuantity></Item>
<Item><rasd:HostResource>ovf:/disk/vmdisk1</rasd:HostResource><rasd:ResourceType>17</rasd:ResourceType></Item>
<Item><rasd:HostResource>ovf:/disk/vmdisk2</rasd:HostResource><rasd:ResourceType>17</rasd:ResourceType></Item>
<Item><rasd:Connection>VM Network</rasd:Connection><rasd:ResourceType>10</rasd:ResourceType></Item>
<vmw:Config ovf:required="false" vmw:key="firmware" vmw:value="efi"/></VirtualHardwareSection></VirtualSystem></Envelope>"""


class OvfTests(SimpleTestCase):
    def test_what_an_ovf_says(self):
        self.assertEqual(vmware.described(OVF), {"name": "web 01 (old)", "vcpu": 4, "memory": 6144, "cards": ["VM Network"], "disks": ["d1.vmdk", "d2.vmdk"],
                                                 "profile": "sles15", "uefi": True, "secure": False})
        self.assertEqual(vmware.described(OVF.replace("byte * 2^20", "GigaBytes").replace(">6144<", ">2<"))["memory"], 2048)
        for text in ("<Envelope", OVF.replace("</Envelope>", "<VirtualSystem/></Envelope>")):
            with self.assertRaises(OperationError):
                vmware.described(text)

    def test_the_operating_system(self):
        for told, profile in (("windows2022srvNext_64Guest", "windows2022"), ("Microsoft Windows Server 2025 (64-bit)", "windows2025"), ("windows9Server64Guest", "windows"),
                              ("rhel9_64Guest", "rhel9"), ("darwin22_64Guest", "linux"), ("otherLinux64Guest", "linux")):
            self.assertEqual(vmware.profile_of(told), profile)


@unittest.skipUnless(shutil.which("qemu-img"), "no qemu-img")
class HostTests(SimpleTestCase):
    """The host's script, as it is sent."""

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.raw = self.dir / "a.raw"
        self.raw.write_bytes(bytes(2 << 20) + b"molnheim" * 4096 + bytes(6 << 20))
        self.compute = SimpleNamespace(name="h1", type=4)

    def vmdk(self, name, kind):
        subprocess.run(["qemu-img", "convert", "-O", "vmdk", "-o", f"subformat={kind}", self.raw, self.dir / name], check=True)

    def ova(self, **files):
        with tarfile.open(self.dir / "t.ova", "w") as archive:
            for name, data in files.items():
                item = tarfile.TarInfo(name.replace("_", "."))
                item.size = len(data)
                archive.addfile(item, io.BytesIO(data))

    def convert(self, source, name, **more):
        target = self.dir / "out.qcow2"
        vmware.ask(self.compute, {"do": "convert", "source": str(self.dir / source), "name": name, "target": str(target)}, 60, **more)
        same = subprocess.run(["qemu-img", "compare", self.raw, target], stdout=subprocess.DEVNULL).returncode == 0
        target.unlink()
        return same

    def test_a_disk_inside_an_ova(self):
        self.vmdk("d1.vmdk", "streamOptimized")
        data = (self.dir / "d1.vmdk").read_bytes()
        self.ova(vm_ovf=OVF.encode(), d1_vmdk=data, d2_vmdk=data, vm_mf=b"SHA256")
        found = vmware.look(self.compute, str(self.dir / "t.ova"))
        self.assertEqual((found["name"], found["disks"]), ("web-01-old", [{"name": "d1.vmdk", "size": self.raw.stat().st_size}, {"name": "d2.vmdk", "size": self.raw.stat().st_size}]))
        seen = []
        self.assertTrue(self.convert("t.ova", "d2.vmdk", at_progress=seen.append))

    def test_loose_disks(self):
        self.vmdk("flat.vmdk", "monolithicFlat")
        self.vmdk("one.vmdk", "monolithicSparse")
        for name in ("flat.vmdk", "one.vmdk"):
            self.assertEqual(vmware.look(self.compute, str(self.dir / name))["disks"][0]["name"], name)
            self.assertTrue(self.convert(name, name))

    def test_a_disk_that_leads_to_a_file_of_the_host_is_refused(self):
        secret = self.dir / "secret"
        secret.mkdir()
        (secret / "shadow").write_bytes(b"root:x" + bytes(4096))
        head = "# Disk DescriptorFile\nversion=1\nCID=fffffffe\nparentCID=ffffffff\ncreateType=\"monolithicFlat\"\n"
        for index, text in enumerate((head + f'RW 8 FLAT "{secret}/shadow" 0\n', head + 'RW 8 FLAT "secret/shadow" 0\n', head + 'RW 8 FLAT "../x" 0\n',
                                      head + "RW 8 VMFSRDM\n", head + 'parentFileNameHint="base.vmdk"\nRW 8 FLAT "a.raw" 0\n')):
            (self.dir / "evil.vmdk").write_text(text)
            with self.subTest(index), self.assertRaises(OperationError):
                self.convert("evil.vmdk", "evil.vmdk")
        self.vmdk("ok.vmdk", "monolithicSparse")
        good = bytearray((self.dir / "ok.vmdk").read_bytes())
        self.ova(vm_vmdk=(head + 'RW 8 FLAT "a.raw" 0\n').encode(), child_vmdk=bytes(good[:512]) + b'# Disk DescriptorFile\nparentFileNameHint="/etc/shadow"\n' + bytes(good[600:]),
                 empty_vmdk=bytes(good[:12]) + bytes(8) + bytes(good[20:]))
        for name in ("vm.vmdk", "child.vmdk", "empty.vmdk", "../a.raw", "none.vmdk"):
            with self.subTest(name), self.assertRaises(OperationError):
                self.convert("t.ova", name)
        self.assertFalse((self.dir / "out.qcow2").exists())

    def test_a_file_that_is_there_is_kept_and_a_stop_leaves_none(self):
        self.vmdk("one.vmdk", "monolithicSparse")
        (self.dir / "out.qcow2").write_text("mine")
        with self.assertRaises(OperationError):
            self.convert("one.vmdk", "one.vmdk")
        self.assertEqual((self.dir / "out.qcow2").read_text(), "mine")
        (self.dir / "out.qcow2").unlink()

        def stop(_percent):
            raise Cancelled
        with self.assertRaises(Cancelled):
            self.convert("one.vmdk", "one.vmdk", at_progress=stop)

    def test_a_host_that_answers_nothing(self):
        for script, words in (("import sys; sys.stderr.write('sudo: a password is required'); sys.exit(1)", "root"), ("import sys; sys.exit(255)", "over SSH")):
            with patch.object(vmware, "_command", return_value=[sys.executable, "-c", script]), self.assertRaisesRegex(OperationError, words):
                vmware.ask(self.compute, {}, 5)


class JobTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("vw", "vw@example.com", "pw")
        self.client.force_login(self.user)
        self.compute = Compute.objects.create(name="h1", hostname="192.0.2.7", login="root", type=2)
        self.pool = MagicMock()
        self.pool.info.return_value = [2, 10, 5, 5]
        self.files = ["web.ova", "db.vmdk", "db-flat.vmdk", "x.qcow2"]
        self.pool.listVolumes.side_effect = lambda: list(self.files)
        self.conn = self.enterContext(patch.object(vmware, "wvmCreate")).return_value
        self.conn.file_pools.return_value = {"vms": (self.pool, "/srv/vms")}
        self.conn.wvm.lookupByUUIDString.side_effect = error = libvirtError("none")
        error.err = (VIR_ERR_NO_DOMAIN,)
        self.raw = {"compute": self.compute.pk, "name": "web", "source": "vms/web.ova", "source_disks": ["a.vmdk", "b.vmdk"], "import_pool": "vms",
                    "devices": [["disk", "sata"]], "networks": "default", "machine": "q35", "arch": "x86_64"}

    def op(self, params):
        op = SimpleNamespace(params=params, intent={"uuid": "u", "total": 200}, cancel_requested=False)
        op.refresh_from_db = lambda fields: None
        return op

    def test_the_disks_become_the_volumes_the_vm_is_made_of(self):
        params = vmware.ImportVMware().normalize(self.raw)
        self.assertEqual((params["images"], params["devices"]), ("vms/web.qcow2,vms/web-disk2.qcow2", [["disk", "sata"]] * 2))
        op, asked = self.op(params), []
        with patch.object(vmware, "ask", side_effect=lambda _host, data, _limit, tell: (asked.append(data), tell(50))), \
                patch.object(CreateInstance, "run", side_effect=lambda op, ctx: {"images": op.params["images"], "copied": op.params["import_pool"]}):
            self.assertEqual(vmware.ImportVMware().run(op, MagicMock()), {"images": params["images"], "copied": ""})
        self.assertEqual([(data["source"], data["name"], data["target"]) for data in asked],
                         [("/srv/vms/web.ova", "a.vmdk", "/srv/vms/web.qcow2"), ("/srv/vms/web.ova", "b.vmdk", "/srv/vms/web-disk2.qcow2")])
        self.assertIs(op.params, params)

    def test_what_a_failure_wrote_is_deleted(self):
        params = vmware.ImportVMware().normalize(self.raw)

        def convert(_host, data, _limit, _tell):
            self.files.append(data["target"].rpartition("/")[2])
        with patch.object(vmware, "ask", side_effect=convert), patch.object(CreateInstance, "run", side_effect=OperationError("no")), self.assertRaises(OperationError):
            vmware.ImportVMware().run(self.op(params), MagicMock())
        self.assertEqual({call.args[0] for call in self.pool.storageVolLookupByName.call_args_list}, {"web.qcow2", "web-disk2.qcow2"})
        self.pool.storageVolLookupByName.reset_mock()
        op = self.op(params)
        op.cancel_requested = True
        with self.assertRaises(Cancelled):
            vmware.ImportVMware().run(op, MagicMock())
        self.pool.storageVolLookupByName.assert_not_called()

    def test_the_host_is_chosen_first(self):
        url = reverse("instances:import_vm")
        other = Compute.objects.create(name="h2", hostname="192.0.2.8", login="root", type=2)
        up = {self.compute.pk, other.pk}
        with patch("computes.views.read_hosts"), patch.object(Compute, "status", property(lambda host: host.pk in up)):
            self.assertEqual(list(self.client.get(url).context["hosts"]), [self.compute, other])
            self.assertRedirects(self.client.get(url, {"host": other.pk}), reverse("instances:import_vm", args=[other.pk]), fetch_redirect_response=False)
            up.discard(self.compute.pk)
            self.assertRedirects(self.client.get(url), reverse("instances:import_vm", args=[other.pk]), fetch_redirect_response=False)

    def test_the_page(self):
        url = reverse("instances:import_vm", args=[self.compute.pk])
        page = self.client.get(url)
        self.assertEqual(page.context["exports"], ["vms/db.vmdk", "vms/web.ova"])
        self.conn.get_firmwares.return_value = ["BIOS", "UEFI"]
        self.conn.get_networks.return_value = ["lan", "dmz"]
        self.conn.get_machine_types.return_value = ["q35"]
        self.conn.get_network_models.return_value = ["virtio", "e1000e"]
        self.conn.get_disk_bus_types.return_value = ["sata", "virtio"]
        self.conn.get_video_models.return_value = ["vga"]
        with patch.object(vmware, "ask", return_value={"ovf": OVF, "disks": [{"name": "d2.vmdk", "size": 5}, {"name": "d1.vmdk", "size": 7}]}), \
                patch("instances.own_vm.cpu_choices", return_value={"host-model": ""}):
            page = self.client.get(url, {"source": "vms/web.ova"})
            form = page.context["form"]
            self.assertEqual((form["name"].value(), form["firmware"].value(), form["guest_profile"].value()), ("web-01-old", "UEFI", "sles15"))
            self.assertContains(page, "VM Network in VMware")
            with patch.object(vmware.jobs, "submit") as submit, patch.object(vmware.jobs, "remember_job"):
                submit.return_value.pk = "7e4d0420-1c84-4817-a230-e73ea98b675e"
                self.client.post(url, {"import": "1", "source": "vms/web.ova", "name": "web", "guest_profile": "sles15", "vcpu": 4, "memory": 6144, "firmware": "UEFI",
                                       "storage": "vms", "drivers": "safe", "network0": "dmz", "submission_key": "key-import01", "vm_group": "Web"})
        kind, _user, raw, _key = submit.call_args.args
        self.assertEqual(kind, "instance.import")
        self.assertEqual({key: raw[key] for key in ("source_disks", "devices", "net_model", "networks", "memory", "firmware", "listener_addr", "import_pool")},
                         {"source_disks": ["d1.vmdk", "d2.vmdk"], "devices": [["disk", "sata"]], "net_model": "e1000e", "networks": "dmz", "memory": 6144,
                          "firmware": "UEFI", "listener_addr": "127.0.0.1", "import_pool": "vms"})
        json.dumps(vmware.ImportVMware().normalize(raw))
        self.assertEqual(_new_disks(vmware.ImportVMware().normalize(raw)), {"vms": {"web": 7, "web-disk2": 5}})
        self.assertEqual((raw["vm_group"], raw["cluster_id"]), ("Web", Cluster.default().pk))
        for source in ("vms/x.qcow2", "vms/../a.ova", "no/web.ova", "vms/none.ova"):
            with self.subTest(source), self.assertRaises(OperationError):
                vmware.source_path(self.compute, source)
        self.client.force_login(get_user_model().objects.create_user("plain"))
        self.assertNotEqual(self.client.get(url).status_code, 200)
