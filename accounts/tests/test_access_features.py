"""Group quotas, roles that ask for two-factor sign-in, access that ends, new VMs by users who are no
superusers, their disks and network cards, and the page that tells what a user may do."""
import os
import unittest
from contextlib import nullcontext
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.messages import get_messages
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_otp.oath import totp
from django_otp.plugins.otp_totp.models import TOTPDevice

from accounts.gate import barred, end_expired
from accounts.models import ApiToken, GroupInventory, GroupQuota, Role, UserAttributes, UserInstance
from accounts.rights import create_places, vm_rights
from appsettings.settings import get_settings
from computes.models import Compute
from computes.utils import refresh_instance_database
from instances import own_vm
from instances.jobs import CreateInstance
from instances.models import Instance
from instances.utils import check_user_quota, quota_message
from logs.models import Logs
from operations import claims
from operations.models import Operation
from vrtManager.tests import livetest
from vrtManager.util import OperationError, render


def member(name, role, group="af-group", **inventory):
    """A user in a group with the role, and its inventory when one is given."""
    user = get_user_model().objects.create_user(name, password="pw")
    group, created = Group.objects.get_or_create(name=group)
    if created:
        group.roles.add(Role.objects.get(name=role))
        if inventory:
            clusters = inventory.pop("clusters", ())
            GroupInventory.objects.create(group=group, **inventory).clusters.set(clusters)
    user.groups.add(group)
    return user


class GroupQuotaTests(TestCase):
    def setUp(self):
        get_settings()
        self.a, self.b = member("af-a", "User"), member("af-b", "User")
        self.group = Group.objects.get(name="af-group")
        UserAttributes.objects.create(user=self.a, max_instances=-1, max_cpus=-1, max_memory=-1, max_disk_size=-1)
        self.host = Compute.objects.create(name="af", hostname="192.0.2.90", login="", password="", type=1)
        self.vms = [Instance.objects.create(compute=self.host, name=f"af-{n}", uuid=f"00000000-0000-4000-8000-00000000090{n}") for n in range(3)]
        for vm, user in zip(self.vms, (self.a, self.b)):
            UserInstance.objects.create(user=user, instance=vm)
        reader = mock.Mock(**{"get_vcpu.return_value": 2, "get_memory.return_value": 1024, "get_disk_devices.return_value": [{"size": 10 << 30}],
                              "cached_reads.side_effect": lambda: nullcontext()})
        for patcher in (mock.patch("instances.utils.wvmInstance", return_value=reader), mock.patch.object(Compute, "status", True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def exceeded(self, *adds, **where):
        result = check_user_quota(self.a, *adds, **where)
        return "; ".join(render(m["text"], m["values"], str) for m in quota_message(result)) if result else ""

    def test_the_members_vms_count_together(self):
        GroupQuota.objects.create(group=self.group, max_cpus=6)
        self.assertEqual(self.exceeded(1, 2, 0, 0), "")
        self.assertEqual(self.exceeded(1, 3, 0, 0), "The vCPU quota is reached for the group af-group (7 > 6)")
        self.assertIn("group", self.exceeded(0, 3, 0, 0, vm=self.vms[0]))
        self.assertEqual(self.exceeded(0, 9, 0, 0, vm=self.vms[2]), "")  # none of the group's VMs
        # another member's VM being made counts too
        Operation.objects.create(kind="instance.create", user=self.b, username="af-b", submission_key="key-af000001", params={},
                                 intent={"uuid": "x", "compute": self.host.pk, "quota": {"cpus": 1, "memory": 1, "disk": 1}})
        self.assertIn("group", self.exceeded(1, 2, 0, 0))
        self.assertIn(f"quota:group:{self.group.pk}", claims.quota_keys(self.b))

    def test_a_group_with_an_inventory_counts_the_vms_there(self):
        inventory = GroupInventory.objects.create(group=self.group)
        inventory.instances.set(self.vms[1:])
        GroupQuota.objects.create(group=self.group, max_instances=2)
        self.assertEqual(self.exceeded(1, 0, 0, 0, place=Instance(compute=self.host)), "")  # a new VM is not there
        inventory.everything = True
        inventory.save()
        self.assertIn("virtual machines is reached for the group", self.exceeded(1, 0, 0, 0, place=Instance(compute=self.host)))

    def test_the_group_form_sets_and_clears_it(self):
        self.client.force_login(get_user_model().objects.create_superuser("af-root", "r@example.com", "pw"))
        url = reverse("admin:group_update", args=[self.group.pk])
        for limits, saved in (({"max_cpus": 8, "max_memory": 4}, (8, 4096)), ({"max_cpus": "", "max_memory": ""}, None)):
            seen = self.client.get(url).context["seen"]
            data = {"name": "af-group", "scope": "given", "seen": seen, "users": [self.a.pk], **limits}
            self.assertRedirects(self.client.post(url, data), reverse("admin:group_list"))
            self.assertEqual(GroupQuota.objects.filter(group=self.group).values_list("max_cpus", "max_memory").first(), saved)


@override_settings(OTP_ENABLED=True)
class RequiredOtpTests(TestCase):
    def setUp(self):
        self.user = member("otp-user", "Panel administrator", group="otp-group")
        Role.objects.filter(name="Panel administrator").update(require_otp=True)
        self.client.force_login(self.user)

    def test_the_user_sets_up_a_code_before_anything_else(self):
        enroll = reverse("accounts:otp_enroll")
        self.assertRedirects(self.client.get(reverse("index")), enroll)
        self.assertEqual(barred(self.user), "otp")
        self.assertContains(self.client.get(enroll), "Your role asks for two-factor sign-in")
        device = TOTPDevice.objects.get(user=self.user)
        self.assertFalse(device.confirmed)
        self.assertContains(self.client.post(enroll, {"code": f"{(totp(device.bin_key) + 1) % 10**6:06d}"}), "not right", status_code=400)
        TOTPDevice.objects.filter(pk=device.pk).update(throttling_failure_timestamp=None, throttling_failure_count=0)
        self.assertRedirects(self.client.post(enroll, {"code": f"{totp(device.bin_key):06d}"}), reverse("index"))
        self.assertIsNone(barred(self.user))
        self.assertEqual(self.client.get(reverse("index")).status_code, 200)
        self.assertRedirects(self.client.get(enroll), reverse("index"))  # a second device is not made
        self.assertEqual(TOTPDevice.objects.filter(user=self.user).count(), 1)

    def test_its_api_tokens_wait_too_and_other_roles_do_not_ask(self):
        _token, key = ApiToken.objects.create(self.user, name="t")
        response = self.client_class().get(reverse("client-me"), HTTP_AUTHORIZATION=f"Token {key}", secure=True)
        self.assertContains(response, "two-factor", status_code=401)
        self.assertIsNone(barred(member("otp-other", "User", group="otp-others")))
        with override_settings(OTP_ENABLED=False):
            self.assertIsNone(barred(self.user))


class AccessEndsTests(TestCase):
    def setUp(self):
        self.user = member("ex-user", "User")
        self.attributes = UserAttributes.objects.create(user=self.user, expires_on=timezone.localdate())
        self.client.force_login(self.user)

    def end(self):
        UserAttributes.objects.filter(user=self.user).update(expires_on=timezone.localdate() - timedelta(days=1))

    def test_the_last_day_is_let_in_and_the_day_after_is_not(self):
        self.assertEqual(self.client.get(reverse("index")).status_code, 200)
        end_expired()
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_active)
        self.end()
        self.assertRedirects(self.client.get(reverse("index")), reverse("accounts:login"))
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_the_worker_blocks_the_user_and_an_unblock_takes_the_end_away(self):
        ApiToken.objects.create(self.user, name="t")
        self.end()
        end_expired()
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active or ApiToken.objects.filter(user=self.user).exists())
        self.assertEqual(Logs.objects.get(message__contains="access ended").message, "User ex-user: block: access ended")
        self.client.force_login(get_user_model().objects.create_superuser("ex-root", "r@example.com", "pw"))
        self.client.post(reverse("admin:user_unblock", args=[self.user.pk]))
        self.assertIsNone(UserAttributes.objects.get(user=self.user).expires_on)

    def test_a_superuser_never_ends(self):
        self.user.is_superuser = True
        self.user.save()
        self.end()
        end_expired()
        self.assertIsNone(barred(get_user_model().objects.get(pk=self.user.pk)))

    def test_the_form_refuses_a_day_that_passed(self):
        self.client.force_login(get_user_model().objects.create_superuser("ex-root", "r@example.com", "pw"))
        url = reverse("admin:user_update", args=[self.user.pk])
        quota = {"max_instances": 1, "max_cpus": 1, "max_memory": 1, "max_disk_size": 1, "max_backup_size": 0}
        for days, status in ((-1, 200), (30, 302)):
            day = timezone.localdate() + timedelta(days=days)
            response = self.client.post(url, {"seen": self.client.get(url).context["seen"], "username": "ex-user", "is_active": "on",
                                              "expires_on": day.isoformat(), **quota})
            self.assertEqual(response.status_code, status)
        self.assertEqual(UserAttributes.objects.get(user=self.user).expires_on, day)
        self.assertContains(self.client.get(url), f'value="{day.isoformat()}"')
        self.assertContains(self.client.get(reverse("admin:user_list")), f"until {day.isoformat()}")


class CreateAndAccessPageTests(TestCase):
    def setUp(self):
        get_settings()
        self.hosts = [Compute.objects.create(name=f"cr-{n}", hostname=f"192.0.2.9{n}", login="", password="", type=1, cluster=f"cr{n}")
                      for n in range(2)]
        from computes.models import Cluster

        self.cluster = Cluster.objects.get(name="cr0")
        self.user = member("cr-user", "Virtual machine administrator", clusters=[self.cluster])
        conn = mock.Mock(**{"get_storages.return_value": ["default"], "get_networks.return_value": ["default"]})
        patcher = mock.patch("instances.own_vm._connect", return_value=conn)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.params = {"name": "mine", "compute": self.hosts[0].pk, "vcpu": 2, "memory": 1024, "max_memory": 1024, "hdd_size": 10,
                       "storage": "default", "networks": "default", "template": "", "images": ""}

    def test_where_and_what_they_create(self):
        self.assertEqual([(host.name, path) for host, path in create_places(self.user)], [("cr-0", "")])
        own_vm.check(self.user, self.params)
        for change in ({"compute": self.hosts[1].pk}, {"images": "default/other.qcow2"}, {"template": "t.qcow2"}, {"host_devices": ["pci"]},
                       {"mac": "52:54:00:00:00:01"}, {"storage": "backups"}, {"networks": "default,default"}, {"extra_disks": ["5"]},
                       {"vm_group": "Other"}, {"hdd_size": "0.5"}):
            with self.subTest(change=change), self.assertRaises(PermissionDenied):
                own_vm.check(self.user, self.params | change)
        with self.assertRaisesRegex(OperationError, "disk quota"):
            own_vm.check(self.user, self.params | {"hdd_size": 21})  # a user's quota is 20 GiB at first
        with self.assertRaises(PermissionDenied):
            own_vm.check(member("cr-plain", "User", group="cr-plain"), self.params)
        Compute.objects.filter(pk=self.hosts[0].pk).update(maintenance_since=timezone.now())
        self.assertEqual(create_places(get_user_model().objects.get(pk=self.user.pk)), [])

    def test_the_job_counts_in_the_quota_and_gives_the_vm_to_its_user(self):
        plan = CreateInstance().plan(self.user, CreateInstance().normalize(self.params))
        self.assertEqual(plan.intent["quota"], {"cpus": 2, "memory": 1024, "disk": 10})
        self.assertIn(claims.quota_key(self.user.pk), plan.claims)
        root = get_user_model().objects.create_superuser("cr-root", "r@example.com", "pw")
        self.assertNotIn("quota", CreateInstance().plan(root, CreateInstance().normalize(self.params)).intent)

    def test_the_access_page_tells_each_right_and_where_it_is_from(self):
        vm = Instance.objects.create(compute=self.hosts[0], name="cr-vm", uuid="00000000-0000-4000-8000-000000000a00")
        given = Instance.objects.create(compute=self.hosts[1], name="cr-given", uuid="00000000-0000-4000-8000-000000000a01")
        UserInstance.objects.create(user=self.user, instance=given, is_snapshot=True)
        self.assertIn("hardware", vm_rights(self.user, vm))
        self.assertNotIn("hardware", vm_rights(self.user, given))
        self.client.force_login(get_user_model().objects.create_superuser("cr-root", "r@example.com", "pw"))
        page = self.client.get(reverse("admin:user_access", args=[self.user.pk]))
        rows = {vm.name: ([str(r) for r in rights], [(str(s), [str(g) for g in gives], [str(x) for x in lacking]) for s, gives, lacking in origin])
                for vm, rights, origin in page.context["rows"]}
        self.assertIn("Disks and network cards", rows["cr-vm"][0])
        self.assertEqual(rows["cr-vm"][1][0][0], "af-group")
        # a snapshot needs the right to change the VM, which this one lacks
        self.assertEqual(rows["cr-given"][1], [("Given on this VM", ["Details", "Power controls", "Open console"], ["Snapshots"])])
        self.assertContains(page, "cr-0")
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse("admin:user_access", args=[self.user.pk])).status_code, 403)


P = livetest.PREFIX


class LiveOwnVMTests(TestCase):
    """On a real libvirt: a user makes a VM, then adds and removes a disk and a card."""

    @classmethod
    def setUpClass(cls):
        if not livetest.enabled():
            raise unittest.SkipTest("Set TEST_LIBVIRT_HOST to run the live libvirt tests")
        from vrtManager.connection import connection_manager

        cls.args = dict(hostname=os.environ["TEST_LIBVIRT_HOST"], login=os.environ.get("TEST_LIBVIRT_LOGIN", ""),
                        password=os.environ.get("TEST_LIBVIRT_PASSWORD", ""), type=int(os.environ.get("TEST_LIBVIRT_TYPE", 4)))
        cls.conn = connection_manager.get_connection(*cls.args.values())
        livetest.cleanup(cls.conn)
        cls.pool = livetest.ensure_pool(cls.conn)
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        try:
            livetest.remove_pool(cls.conn)
        finally:
            super().tearDownClass()

    def test_a_vm_of_ones_own(self):
        get_settings()
        compute = Compute.objects.create(name="live-own", details="test", **self.args)
        user = member("live-own", "Virtual machine administrator", everything=True)
        UserAttributes.objects.create(user=user, max_instances=1, max_cpus=4, max_memory=4096, max_disk_size=3)
        net = self.conn.networkDefineXML(f"<network><name>{P}net</name></network>")
        self.addCleanup(net.undefine)
        net.create()
        self.addCleanup(net.destroy)
        self.client.force_login(user)
        page = self.client.get(reverse("instances:new_vm"))
        self.assertContains(page, livetest.POOL)
        data = {"place": f"{compute.pk}:", "name": f"{P}own", "guest_profile": "linux", "vcpu": 1, "memory": "0.25", "hdd_size": 1,
                "storage": livetest.POOL, "networks": f"{P}net", "submission_key": "key-liveown1"}
        response = self.client.post(reverse("instances:new_vm"), data)
        self.assertEqual([str(m) for m in get_messages(response.wsgi_request)], ["The virtual machine is being made; it is in the list when its job is done."])
        op = Operation.objects.get(kind="instance.create")
        kind = CreateInstance()
        context = mock.Mock()
        kind.precheck(op, context)
        kind.run(op, context)
        op.state = Operation.SUCCEEDED
        op.save()
        claims.Claim.objects.all().delete()
        refresh_instance_database(compute)
        vm = Instance.objects.get(name=f"{P}own")
        self.addCleanup(lambda: self.conn.lookupByName(vm.name).undefine())
        self.assertTrue(UserInstance.objects.filter(user=user, instance=vm).exists())

        def post(name, **fields):
            response = self.client.post(reverse(f"instances:{name}", args=[vm.pk]), fields)
            return [str(m) for m in get_messages(response.wsgi_request)]

        self.assertContains(self.client.get(reverse("instances:instance", args=[vm.pk])), 'id="own-hardware"')
        self.assertIn("quota", post("add_own_disk", pool=livetest.POOL, size="3")[-1])
        post("add_own_disk", pool=livetest.POOL, size="2")
        vm = Instance.objects.get(pk=vm.pk)
        self.assertEqual(len(vm.config_disks), 2)
        added = vm.config_disks[-1]
        self.assertIn(f"{P}own-disk2", added["path"])
        self.assertIn("changed since", post("remove_own_disk", dev=added["dev"], disk_seen="x")[-1])
        from instances.templatetags.vm_states import disk_seen

        post("remove_own_disk", dev=added["dev"], disk_seen=disk_seen(added))
        self.assertEqual(len(Instance.objects.get(pk=vm.pk).config_disks), 1)
        self.assertNotIn(os.path.basename(added["path"]), self.pool.listVolumes())
        self.assertIn("No network", post("add_own_card", network="nope")[-1])
        post("add_own_card", network=f"{P}net")
        cards = Instance.objects.get(pk=vm.pk).config_networks
        self.assertEqual(len(cards), 2)
        post("remove_own_card", mac=cards[-1]["mac"])
        self.assertEqual(len(Instance.objects.get(pk=vm.pk).config_networks), 1)
        self.assertIn("quota", " ".join(str(m) for m in get_messages(self.client.post(
            reverse("instances:new_vm"), data | {"name": f"{P}two", "submission_key": "key-liveown2"}).wsgi_request)))
