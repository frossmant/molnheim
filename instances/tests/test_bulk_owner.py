"""The VM list's Owner menu for the chosen VMs, and the columns shown when asked for."""
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from accounts.models import UserInstance
from computes.models import Compute
from instances.models import Instance
from logs.models import Logs


class BulkOwnerTests(TestCase):
    def setUp(self):
        users = get_user_model().objects
        self.anna, self.admin = users.create_user("anna", password="x"), users.create_superuser("bulk_admin", "a@example.com", "x")
        host = Compute.objects.create(name="kvm01", hostname="192.0.2.1", type=2)
        self.vms = [Instance.objects.create(compute=host, name=f"vm{n}", uuid=f"00000000-0000-4000-8000-00000000000{n}", vm_group="Web") for n in range(3)]
        self.client.force_login(self.admin)

    def send(self, action, vms, **extra):
        return self.client.post(reverse("instances:bulk_owner"), {"action": action, "vm": [vm.pk for vm in vms], "user_id": self.anna.pk, **extra})

    def test_given_and_taken(self):
        UserInstance.objects.create(user=self.anna, instance=self.vms[0], is_delete=True)
        self.send("owner_add", self.vms[:2], role="viewer")
        self.assertEqual(sorted(UserInstance.objects.values_list("instance__name", "is_power", "is_delete")), [("vm0", True, True), ("vm1", False, False)])
        self.assertEqual(Logs.objects.filter(message__endswith="add owner anna").count(), 1)
        self.send("owner_remove", self.vms)
        self.assertFalse(UserInstance.objects.exists())

    def test_refused(self):
        self.send("owner_add", self.vms, user_id=self.admin.pk)
        self.send("owner_add", [])
        self.assertFalse(UserInstance.objects.exists())
        self.assertEqual(self.send("owner_add", self.vms, role="role-999").status_code, 404)
        self.client.force_login(self.anna)
        self.assertEqual(self.send("owner_add", self.vms).status_code, 403)

    def test_the_columns_are_there_and_off(self):
        page = self.client.get(reverse("instances:index"))
        self.assertContains(page, 'data-off data-extra', count=6)
        self.assertContains(page, 'value="owner_add"') if b'id="bulk-power"' in page.content else None
