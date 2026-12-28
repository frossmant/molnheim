"""A protected VM: only a superuser turns its protection on or off; while on, the VM is not deleted nor
restored over (refusals in test_destroy and vmbackups.tests.test_restore_over)."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounts.models import UserInstance
from computes import redundancy
from computes.models import Cluster, Compute
from computes.utils import forget
from instances.models import Instance, InstanceTombstone
from operations import claims
from operations.models import Claim
from instances.tests import test_pending_edits
from logs.models import Logs


class ProtectedTestCase(TestCase):
    setUp = test_pending_edits.PendingEditsTestCase.setUp
    page = test_pending_edits.PendingEditsTestCase.page  # the VM page with its host faked

    def test_only_a_superuser_turns_it_on_and_off(self):
        url = reverse("instances:set_protected", args=[self.instance.id])
        owner = get_user_model().objects.create_user("pr_owner", password="x", is_staff=True)
        UserInstance.objects.create(instance=self.instance, user=owner, is_change=True, is_delete=True)
        self.client.force_login(owner)
        self.assertEqual(self.client.post(url, {"protected": "True"}).status_code, 403)
        self.assertFalse(Instance.objects.get(pk=self.instance.pk).protected)

        self.client.force_login(get_user_model().objects.get(username="pe-admin"))
        self.client.post(url, {"protected": "True"})
        self.assertTrue(Instance.objects.get(pk=self.instance.pk).protected)
        self.client.post(url, {})
        self.assertFalse(Instance.objects.get(pk=self.instance.pk).protected)
        self.assertEqual([m.split(": ")[-1] for m in Logs.objects.filter(instance="pe-vm").order_by("pk").values_list("message", flat=True)],
                         ["protect", "unprotect"])

    def test_the_page_tells_it_and_offers_no_deletion(self):
        doc = self.page()
        (switch,) = doc.xpath("//input[@id='protected']")
        self.assertIsNone(switch.get("checked"))
        self.assertTrue(doc.xpath("//a[@href=$a]", a=reverse("instances:destroy", args=[self.instance.id])))
        Instance.objects.filter(pk=self.instance.pk).update(protected=True)
        doc = self.page()
        (switch,) = doc.xpath("//input[@id='protected']")
        self.assertIsNotNone(switch.get("checked"))
        self.assertFalse(doc.xpath("//a[@href=$a]", a=reverse("instances:destroy", args=[self.instance.id])))
        self.assertIn("This VM is protected", doc.text_content())

    def test_not_changed_while_a_job_holds_the_vm(self):
        # a deletion or a restore over it that runs would not stop
        claims.admit({claims.instance_key(self.instance.uuid): Claim.EXCLUSIVE}, holder="192.0.2.30:1:1")
        self.client.post(reverse("instances:set_protected", args=[self.instance.id]), {"protected": "True"})
        self.assertFalse(Instance.objects.get(pk=self.instance.pk).protected)

    def test_not_changed_when_the_vm_left_its_host_meanwhile(self):
        # its record may be kept, unprotected, for the Removed VMs page: no success is told
        # the first check is the claim's (serialize_instance_mutation); the VM goes after it
        with patch("instances.views._moved_meanwhile", side_effect=[False, True]), \
                patch("instances.views.lock_ownership") as lock:
            response = self.client.post(reverse("instances:set_protected", args=[self.instance.id]),
                                        {"protected": "True"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        lock.assert_called_once()
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Instance.objects.get(pk=self.instance.pk).protected)
        self.assertFalse(Logs.objects.filter(instance="pe-vm").exists())

    def test_the_destroy_page_offers_no_form(self):
        Instance.objects.filter(pk=self.instance.pk).update(protected=True)
        page = self.client.get(reverse("instances:destroy", args=[self.instance.id]))
        self.assertContains(page, "This VM is protected")
        self.assertNotContains(page, 'id="delete_form"')

    def test_remote_restart(self):
        url = reverse("instances:set_remote_restart", args=[self.instance.id])
        (option,) = self.page().xpath("//select[@id='remote-restart']/option")
        self.assertIn("in no redundancy group", option.text)
        self.client.post(url, {"remote_restart": "on"})
        self.assertIsNone(Instance.objects.get(pk=self.instance.pk).remote_restart)
        host = self.instance.compute
        beside = Compute.objects.create(name="beside", hostname="beside", type=2, datacenter=host.site_name, customer=host.customer, cluster=host.cluster)
        group = {"name": "Main", "mode": "pool", "same": False, "both": False, "everyone": False, "room": False, "sides": [{"hosts": [host.pk, beside.pk]}]}
        Cluster.objects.filter(pk=Cluster.of(beside).pk).update(redundancy=[group], failover={"Main": ["Main"]})
        redundancy.tidy()
        self.client.post(url, {"remote_restart": "on"})
        self.assertEqual(self.page().xpath("//select[@id='remote-restart']/option[@selected]/@value"), ["in-" + Cluster.of(beside).redundancy[0]["id"]])
        self.assertEqual(Logs.objects.filter(instance="pe-vm").latest("pk").message.split(": ", 1)[-1], "redundancy: on, in Main")
        # the badge by its name, which tells what is missing
        (badge,) = self.page().xpath("//a[@id='restart-badge']")
        self.assertIn("Redundant, not ready", badge.text_content())
        self.assertIn("BMC", badge.get("title"))
        with patch("instances.restart_copy.state", return_value=[(True, "fits")]):
            self.assertIn("Redundant", self.page().xpath("//a[@id='restart-badge']")[0].text_content())
        Instance.objects.filter(pk=self.instance.pk).update(remote_restart=None, pinned=True)
        self.assertIn("Stays on its host", self.page().xpath("//a[@id='restart-badge']")[0].text_content())
        Instance.objects.filter(pk=self.instance.pk).update(pinned=False)
        self.assertEqual(self.page().xpath("//a[@id='restart-badge']"), [])
        Instance.objects.filter(pk=self.instance.pk).update(remote_restart=True)
        # kept while the VM is away from its host's list
        uuid = self.instance.uuid
        forget(Instance.objects.get(pk=self.instance.pk))
        self.assertTrue(InstanceTombstone.objects.get(uuid=uuid).remote_restart)
        owner = get_user_model().objects.create_user("rr_owner")
        self.client.force_login(owner)
        self.assertEqual(self.client.post(url, {"remote_restart": "on"}).status_code, 403)
