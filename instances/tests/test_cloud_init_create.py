"""A new VM can get a cloud-init NoCloud seed: its hostname and the creating
user's SSH keys on a CD-ROM, read at first boot without the network."""

from types import SimpleNamespace
from unittest.mock import patch

import libvirt
from accounts.models import UserSSHKey
from appsettings.settings import get_settings
from computes.models import Compute
from django.contrib.auth import get_user_model
from django.test import TransactionTestCase
from instances.jobs import CreateInstance
from operations.utils import words
from operations.jobs import Context
from operations.models import Operation, acquire
from vrtManager.util import OperationError

from instances.tests.create_page import BODY

SEED = "/srv/default/cidata-x.iso"


class CloudInitCreateTestCase(TransactionTestCase):
    def setUp(self):
        get_settings()
        self.admin = get_user_model().objects.create_superuser("ci_admin", "a@example.com", "pw")
        self.client.force_login(self.admin)
        UserSSHKey.objects.create(user=self.admin, keyname="laptop", keypublic="ssh-ed25519 AAAA laptop")
        self.compute = Compute.objects.create(name="ci-c", hostname="192.0.2.41", login="root", password="", type=1)
        patcher = patch("instances.jobs.wvmCreate")
        self.conn = patcher.start().return_value
        self.addCleanup(patcher.stop)
        missing = libvirt.libvirtError("no domain")
        missing.get_error_code = lambda: libvirt.VIR_ERR_NO_DOMAIN
        self.conn.wvm.lookupByUUIDString.side_effect = missing  # until the job defines the VM
        self.conn.get_instances.return_value = []
        self.conn.get_networks.return_value = ["default"]
        self.conn.get_network_models.return_value = ["default", "virtio"]
        self.conn.get_cache_modes.return_value = {"none": "Disable cache"}
        self.conn.get_firmwares.return_value = ["BIOS", "UEFI", "UEFI Secure Boot"]
        self.conn.get_dom_capabilities.return_value = {"cpu_modes": ["host-model"]}
        self.conn.get_disk_bus_types.return_value = ["virtio", "sata"]
        self.conn.create_volume.return_value = "/srv/default/api-vm.qcow2"
        self.conn.create_seed.return_value = SEED
        self.conn.get_storage.return_value.XMLDesc.return_value = "<pool type='dir'/>"
        self.conn.get_storage.return_value.name.return_value = "default"

    def post(self, **fields):
        url = f"/api/v1/computes/{self.compute.pk}/instances/create/x86_64/q35/"
        return self.client.post(url, {**BODY, **fields}, content_type="application/json")

    def run_job(self):
        op = Operation.objects.get()
        acquire("molnheim-test:1:a", "molnheim-test")
        Operation.objects.filter(pk=op.pk).update(state=Operation.RUNNING, worker="molnheim-test:1:a")
        op.refresh_from_db()
        CreateInstance().run(op, Context(op, SimpleNamespace(identity="molnheim-test:1:a")))
        return op

    def test_the_seed_goes_into_the_disks_pool_and_a_cdrom(self):
        self.assertEqual(self.post(cloud_init=True).status_code, 202)
        op = self.run_job()
        pool, uuid, hostname, user_data = self.conn.create_seed.call_args.args
        self.assertEqual((pool, uuid, hostname), ("default", op.intent["uuid"], "api-vm"))
        # the same user-data the HTTP datasource serves
        self.assertEqual(user_data.split(), ["#cloud-config", "ssh_authorized_keys:", "-", "ssh-ed25519", "AAAA", "laptop"])
        cdrom = self.conn.create_instance.call_args.kwargs["volumes"][-1]
        self.assertEqual((cdrom["path"], cdrom["device"], cdrom["bus"]), (SEED, "cdrom", "sata"))

    def test_selected_identity_and_hostname(self):
        identity = UserSSHKey.objects.create(user=self.admin, keyname="work", keypublic="ssh-ed25519 BBBB work")
        self.assertEqual(self.post(cloud_init=True, cloud_identity_id=str(identity.pk),
                                   cloud_hostname="guest-01").status_code, 202)
        op = self.run_job()
        self.assertNotIn("BBBB", str(op.params))
        _, _, hostname, user_data = self.conn.create_seed.call_args.args
        self.assertEqual(hostname, "guest-01")
        self.assertIn("BBBB", user_data)
        self.assertNotIn("AAAA", user_data)

    def test_other_users_identity_and_invalid_hostname_are_refused(self):
        other = get_user_model().objects.create_user("other")
        identity = UserSSHKey.objects.create(user=other, keyname="work", keypublic="ssh-ed25519 BBBB work")
        self.assertEqual(self.post(cloud_init=True, cloud_identity_id=str(identity.pk)).status_code, 400)
        self.assertEqual(self.post(cloud_init=True, cloud_hostname="-bad").status_code, 400)
        self.assertFalse(Operation.objects.exists())

    def test_import_copies_disks_in_order_and_seeds_destination(self):
        data = {**BODY, "compute": self.compute.pk, "arch": "x86_64", "machine": "q35", "hdd_size": 0,
                "storage": "", "images": "source/os.qcow2,source/data.raw", "import_pool": "dest",
                "devices": [["disk", "virtio"], ["disk", "scsi"]], "cloud_init": True, "cloud_identity_id": "none"}
        from operations import jobs
        self.conn.get_volume_path.side_effect = ["/source/os.qcow2", "/source/data.raw"]
        self.conn.clone_from_template.side_effect = ["/dest/api-vm.qcow2", "/dest/api-vm-disk2.img"]
        jobs.submit("instance.create", self.admin, data, "test-import-01")
        self.run_job()
        calls = self.conn.clone_from_template.call_args_list
        self.assertEqual([call.args[:3] for call in calls], [
            ("api-vm", "/source/os.qcow2", "dest"), ("api-vm-disk2", "/source/data.raw", "dest")])
        self.assertEqual(self.conn.create_seed.call_args.args[0], "dest")
        self.assertNotIn("AAAA", self.conn.create_seed.call_args.args[-1])
        disks = self.conn.create_instance.call_args.kwargs["volumes"][:2]
        self.assertEqual([(disk["path"], disk["bus"]) for disk in disks],
                         [("/dest/api-vm.qcow2", "virtio"), ("/dest/api-vm-disk2.img", "scsi")])

    def test_partial_import_removes_only_the_new_copy(self):
        from operations import jobs

        data = {**BODY, "compute": self.compute.pk, "arch": "x86_64", "machine": "q35", "hdd_size": 0,
                "storage": "", "images": "source/os,source/data", "import_pool": "dest",
                "devices": [["disk", "virtio"], ["disk", "virtio"]]}
        self.conn.get_volume_path.side_effect = ["/source/os", "/source/data"]
        self.conn.clone_from_template.side_effect = ["/dest/api-vm.img", libvirt.libvirtError("copy failed")]
        jobs.submit("instance.create", self.admin, data, "test-import-02")
        with self.assertRaisesRegex(libvirt.libvirtError, "copy failed"):
            self.run_job()
        self.conn.delete_volume.assert_called_once_with("/dest/api-vm.img")
        self.conn.create_instance.assert_not_called()

    def test_import_refuses_in_use_before_copying(self):
        from instances.jobs import _import_paths
        self.conn.get_volume_path.side_effect = ["/source/os", "/source/data"]
        self.conn.paths_in_use.return_value = {"/source/data"}
        with self.assertRaisesRegex(OperationError, "already in use"):
            _import_paths(self.conn, self.compute, {"images": "source/os,source/data",
                                                    "devices": [["disk", "virtio"], ["disk", "virtio"]]})
        self.conn.clone_from_template.assert_not_called()

    def test_without_cloud_init_there_is_no_seed(self):
        self.post()
        self.run_job()
        self.conn.create_seed.assert_not_called()

    def test_a_seed_needs_a_cdrom_and_a_directory_pool(self):
        kind = CreateInstance()
        params = kind.normalize({**BODY, "compute": self.compute.pk, "arch": "x86_64", "machine": "q35",
                                 "cloud_init": True, "add_cdrom": "None"})
        with self.assertRaisesRegex(OperationError, "CD-ROM"):
            kind.validate(self.admin, params)
        self.conn.get_storage.return_value.XMLDesc.return_value = "<pool type='rbd'/>"
        self.assertEqual(self.post(cloud_init=True, submission_key="key-rbd00001").status_code, 400)
        self.assertFalse(Operation.objects.exists())

    def test_a_failed_create_deletes_the_seed_too(self):
        self.post(cloud_init=True)
        self.conn.create_instance.side_effect = libvirt.libvirtError("define failed")
        with self.assertRaises(libvirt.libvirtError):
            self.run_job()
        deleted = [c.args[0] for c in self.conn.delete_volume.call_args_list]
        self.assertEqual(deleted, ["/srv/default/api-vm.qcow2", SEED])

    @patch("instances.jobs.wvmConnect")
    def test_recovery_names_a_seed_left_behind(self, conn):
        op = Operation(params={**BODY, "template": "", "cloud_init": True},
                       intent={"compute": self.compute.pk, "uuid": "abababab-0000-1111-2222-333333333333",
                               "name": "api-vm"})
        missing = libvirt.libvirtError("no domain")
        missing.get_error_code = lambda: libvirt.VIR_ERR_NO_DOMAIN
        conn.return_value.wvm.lookupByUUIDString.side_effect = missing
        conn.return_value.wvm.storagePoolLookupByName.return_value = SimpleNamespace(
            listVolumes=lambda: ["cidata-abababab-0000-1111-2222-333333333333.iso"])
        outcome = CreateInstance().reconcile(op)
        self.assertEqual(outcome.state, Operation.UNCERTAIN)
        self.assertIn("cidata-abababab-0000-1111-2222-333333333333.iso", words(outcome.error))
