"""Restarting a VM to use its saved settings, its settings' history and rolling back, against libvirt's test driver;
and the page of what needs attention."""
import re
from datetime import timedelta
from unittest.mock import PropertyMock, patch

import libvirt
from lxml import html
from django.contrib.auth import get_user_model
from django.template import Context, Template
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import UserInstance
from computes.models import Compute
from instances import rules
from instances import attention
from instances.jobs import RestartVM
from instances.models import HostAlarm, Instance, PowerSchedule, SavedConfig
from instances.schedules import run_schedules
from operations.models import Operation
from vrtManager.instance.keep import keep, restorable
from vrtManager.util import OperationError

XML = """<domain type='test'><name>hist</name><memory unit='KiB'>{memory}</memory><vcpu>{vcpu}</vcpu><os><type arch='x86_64'>hvm</type></os>
<devices><disk type='file' device='disk'><source file='/vm/{disk}'/><target dev='vda' bus='virtio'/></disk></devices></domain>"""


class WithTestDriver(TestCase):
    def setUp(self):
        self.conn = libvirt.open("test:///default")
        self.addCleanup(self.conn.close)
        self.admin = get_user_model().objects.create_superuser("root1")
        self.client.force_login(self.admin)
        self.host = Compute.objects.create(name="h", hostname="localhost", type=4)
        self.dom = self.conn.defineXML(XML.format(memory=131072, vcpu=1, disk="a.raw"))
        self.addCleanup(self.dom.undefine)
        self.vm = Instance.objects.create(compute=self.host, name="hist", uuid=self.dom.UUIDString())
        for patcher in (patch("vrtManager.connection.connection_manager.get_connection", return_value=self.conn),
                        patch.object(Compute, "status", PropertyMock(return_value=True))):
            patcher.start()
            self.addCleanup(patcher.stop)

    def saved(self, **values):
        """Another saved definition, as made outside the panel."""
        values = {"memory": 131072, "vcpu": 1, "disk": "a.raw", **values}
        self.conn.defineXML(XML.format(**values).replace("</name>", f"</name><uuid>{self.vm.uuid}</uuid>"))

    def fresh(self):
        return Instance.objects.get(pk=self.vm.pk)


class HistoryTests(WithTestDriver):
    @patch("vrtManager.connection.wvmConnect.get_dom_cap_xml", return_value="<domainCapabilities/>")
    @patch("vrtManager.connection.wvmConnect.get_nwfilters", return_value=[])
    def test_restart_keeps_workspace_and_status(self, _filters, _caps):
        from operations import claims
        from operations.models import Claim

        job = Operation.objects.create(kind="instance.restart", state=Operation.RUNNING,
                                       resource=claims.instance_key(self.vm.uuid), params={"instance": self.vm.pk})
        Claim.objects.create(operation=job, resource=job.resource, mode=Claim.EXCLUSIVE)
        page = self.client.get(reverse("instances:instance", args=[self.vm.pk]))
        for marker in ('id="vm-workspace"', 'data-restarting', 'id="settings"', "Open console"):
            self.assertContains(page, marker)
        self.assertEqual(self.client.get(reverse("instances:status", args=[self.vm.pk])).status_code, 200)

    def test_the_logs_stay_on_the_page_while_a_job_holds_the_vm(self):
        from operations import claims
        from operations.models import Claim

        job = Operation.objects.create(kind="snapshot.create", state=Operation.RUNNING,
                                       resource=claims.instance_key(self.vm.uuid), params={"instance": self.vm.pk})
        Claim.objects.create(operation=job, resource=job.resource, mode=Claim.EXCLUSIVE)
        page = self.client.get(reverse("instances:instance", args=[self.vm.pk]))
        for marker in ('id="vm-limited"', 'data-bs-target="#logs"', 'id="logs_table"', "js/vm_logs.js"):
            self.assertContains(page, marker, count=1)


    @patch("vrtManager.connection.wvmConnect.get_dom_cap_xml", return_value="<domainCapabilities/>")
    @patch("vrtManager.connection.wvmConnect.get_nwfilters", return_value=[])
    def test_overview_only_offers_pending_fixes(self, _filters, _caps):
        url = reverse("instances:instance", args=[self.vm.pk])
        with patch("instances.fixes.pending_findings", return_value=[]):
            page = self.client.get(url)
            self.assertNotContains(page, 'id="fix-dialog"')
            self.assertContains(page, 'id="logs-tab"', count=1)
            self.assertContains(page, 'id="logs_table"', count=1)
        viewer = get_user_model().objects.create_user("viewer")
        viewer.userinstance_set.create(instance=self.vm)
        self.client.force_login(viewer)
        self.assertNotContains(self.client.get(url), 'id="logs_table"')
        self.client.force_login(self.admin)
        finding = rules.Finding(rules.BUILTIN["agent-channel"], "guest-agent", "—", text="agent")
        with patch("instances.fixes.pending_findings", return_value=[(finding, "signature")]):
            self.assertContains(self.client.get(url), 'data-bs-target="#fix-dialog"')

    def test_clean_comparison_reused_until_either_xml_changes(self):
        from instances.drift import live_drift

        xml = f"<domain><uuid>{self.vm.uuid}</uuid></domain>"
        with patch("vrtManager.instance.drift.drift", return_value=[]) as compare:
            live_drift(xml, xml)
            live_drift(xml, xml)
            compare.assert_called_once()
            live_drift(xml + " ", xml)
            live_drift(xml, xml + " ")
            self.assertEqual(compare.call_count, 3)

    def test_each_saved_definition_is_kept_once_with_what_the_panel_did(self):
        page = reverse("instances:history", args=[self.vm.pk])
        self.client.get(page)
        self.client.get(page)
        self.assertEqual(self.vm.saved_configs.count(), 1)
        self.saved(memory=262144)
        response = self.client.get(page)
        self.assertContains(response, "Changed outside the panel")
        self.assertContains(response, "128 MiB → 256 MiB")
        Operation.objects.create(kind="panel.change", username="alice", submission_key="k1", resource="instance:" + self.vm.uuid,
                                 state=Operation.SUCCEEDED, result={"action": "set vCPUs to 2"}, finished_at=timezone.now())
        self.saved(memory=262144, vcpu=2)
        self.assertContains(self.client.get(page), "set vCPUs to 2 · alice")

    def test_the_oldest_go_and_passwords_are_not_kept(self):
        with patch.object(SavedConfig, "KEPT", 3):
            for memory in range(1, 6):
                SavedConfig.note(self.vm, f"<domain><memory>{memory}</memory><devices><graphics type='vnc' passwd='sesame'/></devices></domain>")
        self.assertEqual([re.search(r"<memory>(\d)", row.xml).group(1) for row in self.vm.saved_configs.all()], ["5", "4", "3"])
        self.assertFalse(self.vm.saved_configs.filter(xml__contains="sesame").exists())

    def test_rolling_back_is_of_the_chosen_settings_and_is_a_version_itself(self):
        page = reverse("instances:history", args=[self.vm.pk])
        self.client.get(page)
        first = self.vm.saved_configs.get()
        self.saved(memory=262144, vcpu=2)
        response = self.client.get(page, {"version": first.pk})
        self.assertEqual({row["key"] for row in response.context["rows"]}, {"memory:", "vcpus:"})
        url = reverse("instances:restore_settings", args=[self.vm.pk, first.pk])
        self.client.post(url, {"keep": ["memory:"], "seen": "older"})
        self.assertEqual(self.fresh().config_memory, 256)
        self.client.post(url, {"keep": ["memory:"], "seen": response.context["seen"]})
        self.assertEqual((self.fresh().config_memory, self.fresh().config_vcpu), (128, 2))
        self.client.get(page)
        self.assertEqual(self.vm.saved_configs.count(), 3)

    def test_disks_that_changed_since_are_not_rolled_back(self):
        # the older file may be the base of a snapshot taken since
        page = reverse("instances:history", args=[self.vm.pk])
        self.client.get(page)
        first = self.vm.saved_configs.get()
        self.saved(disk="a.snap1", memory=262144)
        response = self.client.get(page, {"version": first.pk})
        self.assertTrue(response.context["kept_disks"])
        self.assertEqual({row["key"]: row["fixed"] for row in response.context["rows"]}, {"memory:": False, "disk:vda": True})
        self.client.post(reverse("instances:restore_settings", args=[self.vm.pk, first.pk]),
                         {"keep": ["memory:", "disk:vda"], "seen": response.context["seen"]})
        self.assertIn("a.snap1", self.fresh().inst_xml)
        self.assertEqual(self.fresh().config_memory, 256)  # all or none

    def test_it_is_for_superusers(self):
        user = get_user_model().objects.create_user("owner")
        UserInstance.objects.create(user=user, instance=self.vm, is_change=True)
        self.client.force_login(user)
        self.assertEqual(self.client.get(reverse("instances:history", args=[self.vm.pk])).status_code, 403)


class RollBackXmlTests(SimpleTestCase):
    def test_a_bus_change_comes_back_as_one_disk_and_the_console_keeps_its_password(self):
        old = """<domain><cpu mode="host-model"/><devices><disk type="file" device="disk"><source file="/a"/><target dev="sda" bus="sata"/></disk>
            <graphics type="vnc" keymap="sv"/></devices></domain>"""
        new = """<domain><cpu mode="host-passthrough"/><devices><disk type="file" device="disk"><source file="/a"/><target dev="vda" bus="virtio"/></disk>
            <graphics type="vnc" keymap="de" passwd="sesame"/></devices></domain>"""
        self.assertTrue(restorable(old, new))
        xml, left = keep(old, new, ["disk:sda", "disk:vda", "graphics:vnc", "cpu:"], exact=True)
        self.assertEqual((left, xml.count("<disk"), 'dev="sda"' in xml, 'passwd="sesame"' in xml, 'mode="host-model"' in xml),
                         ([], 1, True, True, True))


class RestartTests(WithTestDriver):
    def setUp(self):
        super().setUp()
        self.dom.create()
        self.saved(memory=262144)
        self.addCleanup(lambda: self.dom.isActive() and self.dom.destroy())

    def job(self):
        op = Operation.objects.create(kind="instance.restart", user=self.admin, username="root1", submission_key="restart-1",
                                      params={"instance": self.vm.pk}, intent={"compute": self.host.pk, "uuid": self.vm.uuid})

        class Ctx:
            phases = []

            def record_intent(self, **values):
                op.intent = {**op.intent, **values}

            def set_phase(self, text):
                self.phases.append(text)
        return op, Ctx()

    @patch("vrtManager.instance.wvmInstance.check_start_hostdevs")
    def test_it_shuts_down_and_starts_with_the_saved_settings(self, _check):
        Instance.objects.filter(pk=self.vm.pk).update(config_differs=True)
        op, ctx = self.job()
        self.assertEqual(self.fresh().memory, 128)
        with patch("vrtManager.instance.wvmInstance.start", lambda proxy: proxy.instance.create()):
            RestartVM().run(op, ctx)
        self.assertEqual((self.fresh().memory, self.fresh().config_differs), (256, False))
        self.assertEqual(RestartVM().reconcile(op).state, Operation.SUCCEEDED)

    @patch("vrtManager.instance.wvmInstance.check_start_hostdevs")
    @patch("vrtManager.instance.wvmInstance.shutdown")
    def test_a_guest_that_stays_is_not_forced(self, _shutdown, _check):
        op, ctx = self.job()
        with patch.object(RestartVM, "wait", -1), self.assertRaisesRegex(OperationError, "Nothing was forced"):
            RestartVM().run(op, ctx)
        self.assertTrue(self.dom.isActive())
        self.assertEqual(RestartVM().reconcile(op).state, Operation.FAILED)

    def test_now_later_and_not_after_all(self):
        url = reverse("instances:restart_vm", args=[self.vm.pk])
        self.client.post(url, {"submission_key": "restart-now"})
        self.assertEqual(Operation.objects.get(kind="instance.restart").params, {"instance": self.vm.pk})
        Operation.objects.all().delete()
        due = timezone.now() + timedelta(hours=1)
        self.client.post(url, {"when": "later", "due": "2001-01-01T10:00"})
        self.assertFalse(PowerSchedule.objects.exists())
        for _again in range(2):
            self.client.post(url, {"when": "later", "due": due.strftime("%Y-%m-%dT%H:%M")})
        row = PowerSchedule.objects.get()
        self.assertEqual((row.action, row.daily), ("restart", False))
        PowerSchedule.objects.update(due=timezone.now())
        run_schedules()
        self.assertTrue(Operation.objects.filter(kind="instance.restart").exists())
        self.client.post(url, {"when": "later", "due": due.strftime("%Y-%m-%dT%H:%M")})
        self.client.post(url, {"when": "cancel"})
        self.assertFalse(PowerSchedule.objects.exists())

    def test_a_running_vm_takes_another_size_for_its_next_start(self):
        self.client.post(reverse("instances:resizevm_cpu", args=[self.vm.pk]), {"vcpu": "4", "cur_vcpu": "2"})
        self.client.post(reverse("instances:resize_memory", args=[self.vm.pk]), {"memory": "512", "cur_memory": "384"})
        vm = self.fresh()
        self.assertEqual((vm.vcpu, vm.memory, vm.config_vcpu, vm.config_cur_vcpu, vm.config_memory, vm.config_cur_memory),
                         (1, 128, 4, 2, 512, 384))
        self.assertEqual({row["key"] for row in vm.config_drift}, {"memory:", "vcpus:"})


class AttentionTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("root1"))
        self.host = Compute.objects.create(name="h", hostname="192.0.2.9", type=4)

    def test_inventory_agent_and_disk_refresh(self):
        vm = Instance.objects.create(compute=self.host, name="win", uuid="u7", disk_warning="old")
        xml = "<domain id='3'><devices><channel><target name='org.qemu.guest_agent.0' state='disconnected'/></channel></devices></domain>"
        vm.note_warnings(xml)
        vm.refresh_from_db()
        self.assertEqual((vm.agent_issue, vm.disk_warning), ("disconnected", ""))
        self.assertContains(self.client.get(reverse("attention")), "Guest agent not connected")
        with patch("instances.utils.vm_states", return_value={}):
            result = self.client.get(reverse("instances:states"), {"inventory": 1}).json()
            self.assertEqual(result["agents"], {f"{self.host.pk}:u7": "disconnected"})
        vm.note_warnings(xml.replace("disconnected", "connected"))
        vm.refresh_from_db()
        self.assertEqual(vm.agent_issue, "")
        self.assertEqual(vm.agent_problem("<domain id='4'/>"), "missing")
        self.assertEqual(vm.agent_problem("<domain/>"), "")

    def test_backup_notice_and_overdue_warning(self):
        from types import SimpleNamespace

        vm = Instance.objects.create(compute=self.host, name="win", uuid="u7")
        rows = [SimpleNamespace(vm=vm, point=None, overdue=late, upcoming=None) for late in (False, True)]
        with patch("instances.attention._unprotected", return_value=rows):
            page = self.client.get(reverse("attention"))
            self.assertContains(page, 'data-level="notice"', count=1)
            self.assertContains(page, 'data-level="warning"', count=1)

    def test_all_hosts_offline(self):
        other = Compute.objects.create(name="h2", hostname="192.0.2.10", type=4)
        for host in (self.host, other):
            HostAlarm.objects.create(compute=host, condition="offline", detail="Offline", observed_at=timezone.now())
        self.assertContains(self.client.get(reverse("attention")), 'data-level="emergency"', count=2)

    def test_it_lists_what_was_found_with_what_to_do(self):
        page = reverse("attention")
        self.assertContains(self.client.get(page), "Nothing needs attention.")
        Instance.objects.create(compute=self.host, name="amber", uuid="u1", config_differs=True)
        Instance.objects.create(compute=self.host, name="blocky", uuid="u2", disk_warning="Disk vda is not a file")
        Instance.objects.create(compute=self.host, name="tmpl", uuid="u3", disk_warning="Disk vda is not a file", is_template=True)
        HostAlarm.objects.create(compute=self.host, condition="cpu", detail="CPU at 99%", observed_at=timezone.now())
        Operation.objects.create(kind="instance.start", username="x", submission_key="f1", state=Operation.FAILED, finished_at=timezone.now())
        response = self.client.get(page)
        self.assertEqual((response.context["total"], attention.count()), (4, 4))
        for text in ("amber", "blocky", "Restart to use saved settings", "CPU at 99%", "Acknowledge all failed jobs"):
            self.assertContains(response, text)
        self.assertContains(response, reverse("tuning"))
        # one list, the gravest first
        rows = html.fromstring(response.content).xpath("//ul[@id='health-list']/li")
        self.assertEqual([(row.get("data-item"), row.xpath(".//@data-level")[0]) for row in rows],
                         [("alarms", "warning"), ("jobs", "warning"), ("disks", "warning"), ("differs", "information")])
        self.assertContains(response, 'class="nav-label">Health</span>')
        self.assertNotContains(response, "tmpl")
        self.assertContains(self.client.get(reverse("index")), page)

    def test_health_groups_disks_and_keeps_scope_beyond_first_hundred(self):
        Instance.objects.bulk_create([
            Instance(compute=self.host, name=f"disk-{n}", uuid=f"u{n}", disk_warning="Repeated disk issue")
            for n in range(101)
        ])
        HostAlarm.objects.create(compute=self.host, condition="offline", detail="Offline", observed_at=timezone.now())
        Operation.objects.create(kind="backup.create", username="x", submission_key="backup", state=Operation.FAILED,
                                 resource="instance:u0", finished_at=timezone.now())
        response = self.client.get(reverse("attention"))
        self.assertContains(response, "Repeated disk issue", count=102)  # and the title of their group
        rows = html.fromstring(response.content).xpath("//ul[@id='health-list']/li")
        self.assertEqual([row.get("data-item") for row in rows[:3]], ["alarms", "jobs", None])
        self.assertEqual(len(rows[2].xpath(".//li[@data-item='disks']")), 101)  # one line for all of them
        self.assertContains(response, 'data-level="critical"', count=2)
        self.assertContains(response, 'data-level="warning"', count=102)
        self.assertContains(response, f'data-host="{self.host.name}"', count=103)

    def test_a_user_has_the_failed_jobs_instead(self):
        self.client.force_login(get_user_model().objects.create_user("owner"))
        self.assertEqual(self.client.get(reverse("attention")).status_code, 403)
        self.assertNotContains(self.client.get(reverse("index")), reverse("attention"))


class WhenTests(SimpleTestCase):
    def test_a_time_is_utc_until_the_browser_shows_its_own(self):
        at = timezone.datetime(2026, 12, 23, 16, 17, 35, tzinfo=timezone.get_fixed_timezone(60))
        page = Template("{% load common_tags %}{{ at|when }}|{{ at|when:'s' }}|{{ none|when|default:'—' }}").render(Context({"at": at, "none": None}))
        self.assertIn('data-local="m" title="2026-12-23 15:17 UTC"', page)
        self.assertIn('data-local="s" title="2026-12-23 15:17:35 UTC"', page)
        self.assertTrue(page.endswith("|—"))
