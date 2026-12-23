from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from lxml import html

from accounts.models import UserAttributes
from computes.models import Compute
from instances import attention, utils
from instances.models import Instance
from instances.tuning import signature
from molnheim.common_tags import vm_notices
from operations.models import Operation

SAVED = """<domain><os><type arch='x86_64' machine='q35'>hvm</type></os><on_crash>destroy</on_crash><devices>
<disk type='block' device='disk'><source dev='/dev/x'/><target dev='vda' bus='virtio'/></disk></devices></domain>"""
RUNNING = SAVED.replace("<domain>", "<domain id='1'>")
AGENT = "<channel type='unix'><target type='virtio' name='org.qemu.guest_agent.0' state='disconnected'/></channel>"
RIGHTS = {"details", "snapshot"}


class StoredNoticesTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("n-admin", "n@example.com", "pw")
        self.client.force_login(self.admin)
        self.host = Compute.objects.create(name="n", hostname="192.0.2.1", type=4, login="root", password="x")
        self.vm = Instance.objects.create(compute=self.host, name="n-vm", uuid="n1")

    def read(self, running=RUNNING, saved=SAVED):
        self.vm.note_warnings(running)
        self.vm.note_findings(saved)
        self.vm = Instance.objects.get(pk=self.vm.pk)
        self.vm.info = [1]
        return vm_notices(self.vm, RIGHTS, True)

    def acknowledge(self, key, value, saved=SAVED, **data):
        with patch.object(Instance, "inst_xml", saved):
            return self.client.post(reverse("tuning_review", args=[self.vm.pk]),
                                    {"action": "ack", "signature": signature(self.vm, key, value), **data})

    def test_acknowledged_findings_leave_every_list(self):
        # the snapshot finding stands for the disk warning, the agent's for the missing channel
        self.assertEqual(self.read(), ["Guest agent channel missing", "Disk on a block device · vda"])
        self.assertEqual(attention.count(), 2)
        self.assertEqual(self.acknowledge("guest-agent", "—").status_code, 200)
        self.assertEqual((self.read(), attention.count()), (["Disk on a block device · vda"], 1))
        response = self.acknowledge("snapshot-vda", "block", back="1")
        self.assertRedirects(response, reverse("instances:instance", args=[self.vm.pk]), fetch_redirect_response=False)
        self.assertEqual((self.read(), attention.count()), ([], 0))
        # a user who may snapshot is still told why it does not work
        self.assertEqual(vm_notices(self.vm, RIGHTS), [self.vm.disk_warning])
        # another disk that takes no snapshot is news
        more = "<disk type='block' device='disk'><source dev='/dev/y'/><target dev='vdb' bus='virtio'/></disk></devices>"
        self.assertEqual(self.read(saved=SAVED.replace("</devices>", more)), ["Disk on a block device · vdb"])

    def test_a_disconnected_agent_can_be_acknowledged(self):
        running, saved = (xml.replace("<devices>", "<devices>" + AGENT) for xml in (RUNNING, SAVED))
        self.assertIn("Guest agent not connected", self.read(running, saved))
        self.acknowledge("agent-offline", "disconnected", saved)
        self.assertNotIn("Guest agent not connected", self.read(running, saved))
        self.assertFalse(attention.found()["agents"])

    def test_a_finding_gone_meanwhile_sends_the_reader_back(self):
        self.assertEqual(self.acknowledge("nic-x", "e1000", back="1").status_code, 302)
        self.assertEqual(self.acknowledge("nic-x", "e1000").status_code, 409)

    def test_only_the_newest_failed_jobs_are_listed(self):
        Operation.objects.bulk_create(
            Operation(kind="instance.migrate", user=self.admin, username="n-admin", state=Operation.FAILED, resource="x",
                      resource_label="n/x", submission_key=str(i), error=[]) for i in range(attention.JOBS + 5))
        page = self.client.get(reverse("attention"))
        self.assertEqual(len(html.fromstring(page.content).xpath("//section[@id='jobs']//*[contains(@class, 'attention-row')]")), attention.JOBS)
        self.assertContains(page, f"The newest {attention.JOBS} of {attention.JOBS + 5}.")

    def test_the_disk_names_of_the_delete_form_are_keyed(self):
        from hashlib import sha256

        self.assertNotIn(sha256(b"/pool/a").hexdigest(), utils.deletion_disks([{"path": "/pool/a"}]))

    def test_dark_themes_turn_bootstraps_dark_mode_on(self):
        for theme, mode in (("darkly", ["dark"]), ("molnheim-dark", ["dark"]), ("zephyr", [])):
            UserAttributes.objects.update_or_create(user=self.admin, defaults={"theme": theme})
            page = html.fromstring(self.client.get(reverse("accounts:profile")).content)
            self.assertEqual(page.xpath("/html/@data-bs-theme"), mode)


class KeepRunningTests(TestCase):
    def test_keeping_the_running_settings_needs_no_recommendation(self):
        from django.template.loader import render_to_string

        rows = [{"key": "memory:", "label": "Memory", "now": "1", "next": "2"}]
        page = render_to_string("instances/notifications.html", {
            "instance": SimpleNamespace(id=1, config_drift=rows, drift_seen="x"), "can_see_details": True, "can_keep": True,
            "request": SimpleNamespace(user=SimpleNamespace(is_superuser=True))})
        self.assertIn("Keep running settings", page)
        self.assertIn('name="keep"', page)
