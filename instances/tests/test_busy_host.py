"""A VM a job works on may keep its QEMU from answering for minutes, as a backup to slow storage does: it is asked for
nothing that waits for QEMU, and its host does not look offline."""
import threading
from unittest.mock import MagicMock, patch

import libvirt
from django.test import SimpleTestCase, TestCase

from computes.models import Compute
from instances import monitoring
from instances.activity import busy_vms
from instances.models import HostAlarm, HostSample, Instance
from operations.claims import instance_key
from operations.models import Claim, Operation
from vrtManager import connection
from vrtManager.connection import wvmConnect
from vrtManager.domstats import domain_stats
from vrtManager.instance import wvmInstance
from vrtManager.storage import wvmStorages

KINDS = libvirt.VIR_DOMAIN_STATS_BALLOON | libvirt.VIR_DOMAIN_STATS_BLOCK
NOWAIT = libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_NOWAIT


def domain(uuid):
    return MagicMock(**{"UUIDString.return_value": uuid, "state.return_value": [1, 5], "info.return_value": [1, 4096, 2048, 2, 10**9]})


class DomainStatsTests(SimpleTestCase):
    def test_a_vm_at_work_is_not_asked(self):
        quiet, working = domain("quiet"), domain("working")
        wvm = MagicMock(**{"listAllDomains.return_value": [quiet, working], "domainListGetStats.return_value": [(quiet, {"block.count": 1})]})
        records = domain_stats(wvm, KINDS, {"working"}, NOWAIT)
        wvm.domainListGetStats.assert_called_once_with([quiet], KINDS, NOWAIT)
        wvm.getAllDomainStats.assert_not_called()
        self.assertEqual(records[1], (working, {"state.state": 1, "state.reason": 5, "balloon.current": 2048, "vcpu.current": 2, "cpu.time": 10**9}))

    def test_one_call_when_no_vm_works_or_only_states_are_asked(self):
        for kinds, busy in ((KINDS, ()), (libvirt.VIR_DOMAIN_STATS_STATE, {"working"})):
            wvm = MagicMock()
            domain_stats(wvm, kinds, busy)
            wvm.getAllDomainStats.assert_called_once_with(kinds, 0)

    def test_a_backup_whose_progress_is_not_told_goes_on(self):
        vm = wvmInstance.__new__(wvmInstance)
        late = libvirt.libvirtError("cannot acquire state change lock")
        late.err = (libvirt.VIR_ERR_OPERATION_TIMEOUT, 10, "late", 2, "", None, None, 0, 0)
        told = {"type": libvirt.VIR_DOMAIN_JOB_UNBOUNDED, "operation": libvirt.VIR_DOMAIN_JOB_OPERATION_BACKUP, "disk_processed": 5, "disk_total": 9}
        vm.instance = MagicMock(**{"isActive.return_value": 1, "jobStats.side_effect": [late, told, late]})
        self.assertEqual([vm.backup_progress() for _ in range(3)], [(0, 0), (5, 9), (5, 9)])


class SlowHostTests(TestCase):
    def setUp(self):
        self.host = Compute.objects.create(name="slow", hostname="192.0.2.1", type=4, login="r", password="x")
        self.vm = Instance.objects.create(compute=self.host, name="vm", uuid="vm-1")
        monitoring._pending.clear()
        monitoring._late.clear()

    def test_the_vms_at_work(self):
        for kind, uuid in (("backup.create", "vm-1"), ("instance.restart", "vm-2")):
            op = Operation.objects.create(kind=kind, resource=instance_key(uuid), state=Operation.RUNNING)
            Claim.objects.create(operation=op, resource=instance_key(uuid), mode=Claim.EXCLUSIVE)
        self.assertEqual(busy_vms(), {"vm-1"})

    def test_its_live_definition_and_its_storage_are_not_waited_for(self):
        conn = wvmConnect.__new__(wvmConnect)
        one = MagicMock(**{"UUIDString.return_value": "vm-1", "name.return_value": "vm", "XMLDesc.return_value": "<domain/>"})
        conn.wvm = MagicMock(**{"listAllDomains.return_value": [one]})
        self.assertEqual([len(trees) for _name, trees in conn.domain_trees(busy={"vm-1"})], [1])
        one.XMLDesc.assert_called_once_with(libvirt.VIR_DOMAIN_XML_INACTIVE)
        self.assertFalse(self.host.works_on_disks)
        op = Operation.objects.create(kind="backup.create", resource=instance_key("vm-1"), state=Operation.RUNNING)
        Claim.objects.create(operation=op, resource=instance_key("vm-1"), mode=Claim.EXCLUSIVE)
        self.assertTrue(Compute.objects.get(pk=self.host.pk).works_on_disks)
        pool = MagicMock(**{"isActive.return_value": 1, "XMLDesc.return_value": "<pool type='dir'/>", "listVolumes.return_value": [], "info.return_value": [2, 10, 4, 6]})
        storages = wvmStorages.__new__(wvmStorages)
        storages.wvm = MagicMock()
        with patch.object(wvmStorages, "get_storages", return_value=["p"]), patch.object(wvmStorages, "get_storage", return_value=pool):
            self.assertEqual(storages.get_storages_info(measure=False)[0]["free"], 6)
            pool.refresh.assert_not_called()

    def test_a_page_reads_the_saved_definition_and_a_change_the_running_one(self):
        one = MagicMock(**{"UUIDString.return_value": "vm-1"})
        pool = MagicMock(**{"connect.return_value.listAllDomains.return_value": [one], "refresh.return_value": 0})
        op = Operation.objects.create(kind="backup.create", resource=instance_key("vm-1"), state=Operation.RUNNING)
        Claim.objects.create(operation=op, resource=instance_key("vm-1"), mode=Claim.EXCLUSIVE)
        for method, flags, refreshed in (("GET", libvirt.VIR_DOMAIN_XML_INACTIVE, False), ("POST", 0, True), (None, 0, True)):
            one.XMLDesc.reset_mock()
            pool.refresh.reset_mock()
            if method:
                connection._request_started(environ={"REQUEST_METHOD": method})
            try:
                connection.definition(one)
                connection.refresh_pool(pool)
            finally:
                connection._request_finished()
            one.XMLDesc.assert_called_once_with(flags)
            self.assertEqual(pool.refresh.called, refreshed, method)
        Claim.objects.all().delete()
        connection._request_started(environ={"REQUEST_METHOD": "GET"})
        self.addCleanup(connection._request_finished)
        one.XMLDesc.reset_mock()
        connection.definition(one)
        one.XMLDesc.assert_called_once_with(0)

    def test_a_host_that_answered_in_part_is_not_offline(self):
        stuck = threading.Event()
        self.addCleanup(stuck.set)
        proxy = MagicMock(**{"get_memory_usage.return_value": {"percent": 40}, "get_cpu_usage.return_value": {"usage": 7}})
        proxy.host_info = [None, 1024, 8]
        real = threading.Thread.join
        with patch.object(Compute, "status", True), patch.object(Compute, "proxy", proxy), patch.object(Compute, "connection", MagicMock()), \
                patch("instances.monitoring.storage", return_value=30), patch("instances.monitoring.disk_io.host_rates", side_effect=lambda *a: stuck.wait(20)), \
                patch("instances.monitoring.close_old_connections"), \
                patch.object(threading.Thread, "join", lambda thread, timeout=None: real(thread, min(timeout or 1, 1))):
            monitoring.sample()
            sample = HostSample.objects.get()
            self.assertEqual((sample.online, sample.cpu, sample.memory, sample.cores, sample.disk_io), (True, 7, 40, 8, None))
            HostSample.objects.all().delete()
            monitoring.sample()  # it still waits: no reading, and no outage
        self.assertFalse(HostSample.objects.exists())
        self.assertFalse(HostAlarm.objects.exists())
