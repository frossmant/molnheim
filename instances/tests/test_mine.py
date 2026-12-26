"""The dashboard of a user with a few VMs: these, and what is left of the quotas."""
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from accounts.models import GroupQuota, UserAttributes, UserInstance
from computes.models import Compute
from instances.models import Instance


class MineTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("ann")
        self.client.force_login(self.user)
        self.host = Compute.objects.create(name="kvm01", hostname="kvm01", login="root", type=2)
        self.web, self.db, self.mail, self.other = (Instance.objects.create(compute=self.host, name=name, uuid=f"00000000-0000-0000-0000-00000000000{n}") for n, name in enumerate(("web", "db", "mail", "other")))
        UserInstance.objects.create(user=self.user, instance=self.web, is_change=True)
        UserInstance.objects.create(user=self.user, instance=self.db, is_console=False)
        UserInstance.objects.create(user=self.user, instance=self.mail, is_details=False)
        UserAttributes.objects.update_or_create(user=self.user, defaults={"max_instances": 3, "max_cpus": 8, "max_memory": 8192, "max_disk_size": -1})

    def vms(self, state=1):
        found = {self.host.pk: {vm.uuid: [vm.name, state] for vm in (self.web, self.db, self.mail, self.other)}} if state else {self.host.pk: None}
        with patch("instances.utils.host_domain_states", return_value=found):
            return self.client.get(reverse("instances:mine", args=["vms"]))

    def limits(self, size=(4, 2048, 20)):
        with patch("instances.utils._size_of", return_value=size):
            return self.client.get(reverse("instances:mine", args=["limits"]))

    def test_their_vms_with_what_they_may(self):
        page = self.vms()
        self.assertNotContains(page, "other")
        self.assertContains(page, "Active", 3)
        for vm, console in ((self.web, True), (self.db, False), (self.mail, True)):
            self.assertContains(page, reverse("instances:instance", args=[vm.pk]))
            self.assertEqual(reverse("console", args=[self.host.pk, vm.uuid]) in page.content.decode(), console)
        self.assertContains(page, "No backup", 2)  # not of the one whose details they do not see
        self.assertContains(self.vms(state=None), "Host unreachable", 3)
        self.assertEqual(self.client.get(reverse("instances:mine", args=["hosts"])).status_code, 404)

    def test_what_is_left_of_the_quotas(self):
        dashboard = self.client.get(reverse("index"))
        self.assertContains(dashboard, "Your virtual machines")
        self.assertContains(dashboard, "Your limits")
        page = self.limits()
        self.assertEqual([(row["used"], row["limit"], row["percent"]) for row in page.context["quotas"][0]["rows"]], [(3, 3, 100), (12, 8, 100), (6.0, 8.0, 75)])
        self.assertNotContains(page, "Disk")
        self.assertEqual([row["used"] for row in self.limits(None).context["quotas"][0]["rows"]], [3, None, None])
        group = Group.objects.create(name="Web team")
        self.user.groups.add(group)
        GroupQuota.objects.create(group=group, max_instances=10)
        with patch("instances.utils._size_of", side_effect=AssertionError):  # a limit of VMs alone asks no host
            UserAttributes.objects.filter(user=self.user).update(max_cpus=-1, max_memory=-1)
            page = self.client.get(reverse("instances:mine", args=["limits"]))
        self.assertContains(page, "Together with the group Web team")

    def test_who_adds_nothing_has_no_limits(self):
        UserInstance.objects.update(is_change=False)
        self.assertNotContains(self.client.get(reverse("index")), "Your limits")
        self.assertEqual(self.limits().context["quotas"], [])
        self.client.force_login(get_user_model().objects.create_superuser("root"))
        self.assertNotContains(self.client.get(reverse("index")), "Your virtual machines")

    def test_words_for_a_user(self):
        self.assertNotIn("system", [key for key, _title, _query in self.client.get(reverse("operations:jobs")).context["tabs"]])
        self.client.force_login(get_user_model().objects.create_superuser("root"))
        self.assertIn("system", [key for key, _title, _query in self.client.get(reverse("operations:jobs")).context["tabs"]])
