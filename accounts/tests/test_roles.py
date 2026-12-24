"""Users, groups, roles and permissions: a role's permissions reach the members of its groups,
on every VM they see, and the migration to roles gives and takes nothing."""
from importlib import import_module

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from lxml import html

from accounts.models import GroupInventory, Role, UserAttributes, UserInstance
from accounts.rights import CATALOG, VM_FLAGS, VM_RIGHTS, gives_group, manages, sees_all, visible_vms, vm_rights
from computes.utils import _bury, _restore
from admin.views import form_seen
from computes.models import Cluster, Compute
from instances.models import Instance
from instances.utils import check_user_quota
from logs.audit import snapshot
from logs.models import Logs


FLAG_RIGHTS = {right for right, (flag, _codename) in VM_RIGHTS.items() if flag}


def users(name):
    return get_user_model().objects.create_user(name, password="x")


class RoleTests(TestCase):
    def setUp(self):
        self.user = users("ro-user")
        compute = Compute.objects.create(name="ro-host", hostname="127.0.0.1:1", login="", password="", type=1)
        self.vm, self.other = (Instance.objects.create(compute=compute, name=f"ro-{n}", uuid=f"{n * 8}-0000-0000-0000-{n * 12}")
                               for n in "12")

    def fresh(self):  # has_perm() keeps a user's permissions
        return get_user_model().objects.get(pk=self.user.pk)

    def rights(self, vm=None):
        rights = vm_rights(self.fresh(), vm or self.vm)
        return rights if rights is None else set(rights)

    def role(self, name, *codenames):
        role = Role.objects.create(name=name)
        role.permissions.set(Permission.objects.filter(codename__in=codenames, content_type__model="permissionset"))
        return role

    def test_the_catalog_is_every_permission(self):
        listed = [(app, codename) for _section, rows in CATALOG for app, codename, _name, _help in rows]
        kept = Permission.objects.filter(content_type__model="permissionset").values_list("content_type__app_label", "codename")
        self.assertCountEqual(listed, kept)
        self.assertLessEqual({codename for _flag, codename in VM_RIGHTS.values()}, {codename for _app, codename in listed})

    def test_the_default_roles_and_groups(self):
        for group, role in (("Users", "User"), ("Virtual machine administrators", "Virtual machine administrator"),
                            ("Template editors", "Template editor"), ("Auditors", "Auditor"), ("Panel administrators", "Panel administrator")):
            with self.subTest(group):
                group = Group.objects.get(name=group)
                self.assertEqual([r.name for r in group.roles.all()], [role])
                given = Role.objects.get(name=role).permissions.all()
                if hasattr(group, "inventory"):  # its VM permissions count there alone
                    given = given.filter(content_type__app_label="accounts")
                self.assertEqual(set(group.permissions.all()), set(given))
        self.assertFalse(Group.objects.filter(name="Technicians").exists())

    def test_a_group_has_its_roles_permissions_and_nothing_else(self):
        group, one, two = Group.objects.create(name="g"), self.role("one", "power_instances"), self.role("two", "clone_instances")
        self.user.groups.add(group)

        def has():
            return {p.split(".")[1] for p in self.fresh().get_group_permissions()}

        group.roles.set([one, two])
        self.assertEqual(has(), {"power_instances", "clone_instances"})
        one.permissions.add(Permission.objects.get(codename="delete_instances"))
        self.assertEqual(has(), {"power_instances", "clone_instances", "delete_instances"})
        one.permissions.clear()
        self.assertEqual(has(), {"clone_instances"})
        two.groups.clear()
        self.assertEqual(has(), set())
        two.groups.add(group)
        self.assertEqual(has(), {"clone_instances"})
        group.roles.clear()
        self.assertEqual(has(), set())
        group.roles.add(two)
        two.delete()
        self.assertEqual(has(), set())

    def test_a_virtual_machine_administrator_has_every_right_on_every_vm(self):
        self.assertIsNone(self.rights())
        self.user.groups.add(Group.objects.get(name="Virtual machine administrators"))
        self.assertEqual(self.rights(), set(VM_RIGHTS))
        self.assertEqual(self.rights(self.other), set(VM_RIGHTS))

    def test_a_role_without_all_vms_covers_only_the_vms_given(self):
        group = Group.objects.create(name="operators")
        group.roles.add(Role.objects.get(name="Virtual machine operator"))
        self.user.groups.add(group)
        self.assertIsNone(self.rights())
        UserInstance.objects.create(user=self.user, instance=self.vm, is_power=False, is_console=False)
        self.assertEqual(self.rights(), {"details", "power", "console", "passwordless", "media"})
        self.assertIsNone(self.rights(self.other))

    def scoped(self, name, role, **inventory):
        group = Group.objects.create(name=name)
        chosen = {key: inventory.pop(key) for key in ("clusters", "instances") if key in inventory}
        row = GroupInventory.objects.create(group=group, **inventory)
        for key, values in chosen.items():
            getattr(row, key).set(values)
        group.roles.add(Role.objects.get(name=role))
        self.user.groups.add(group)
        return group

    def test_a_groups_rights_count_in_its_inventory_only(self):
        operator = {"details", "power", "console", "passwordless", "media"}
        far = Compute.objects.create(name="ro-far", hostname="127.0.0.2:1", login="", password="", type=1,
                                     datacenter="Lund", customer="Acme", cluster="blue")
        there = Instance.objects.create(compute=far, name="ro-there", uuid="44444444-0000-0000-0000-000000000000")
        for inventory in ({"sites": [["Acme", "Lund"]]}, {"clusters": Cluster.objects.filter(name="blue")}, {"instances": [there]}):
            with self.subTest(inventory):
                group = self.scoped("operators", "Virtual machine operator", **inventory)
                self.assertEqual(self.rights(there), operator)
                self.assertIsNone(self.rights())
                self.assertEqual(list(visible_vms(self.fresh())), [there])
                self.assertFalse(sees_all(self.fresh()))
                self.assertFalse(self.fresh().has_perm("instances.power_instances"))
                # everything of an auditor's gives no power elsewhere
                auditors = Group.objects.get(name="Auditors")
                self.user.groups.add(auditors)
                self.assertEqual((self.rights(there), self.rights()), (operator, {"details"}))
                self.assertTrue(sees_all(self.fresh()))
                self.user.groups.remove(auditors)
                group.delete()
        # another organization's site of the same name is another site
        self.scoped("others", "Virtual machine operator", sites=[["", "Lund"]])
        self.assertIsNone(self.rights(there))

    def test_a_vm_group_has_the_groups_inside_it(self):
        cluster = Cluster.objects.get(name=self.vm.compute.cluster)
        elsewhere = Compute.objects.create(name="ro-other", hostname="127.0.0.3:1", login="", password="", type=1, cluster="green")
        paths = {"in": "Acme", "nested": "Acme / Web / Front", "sibling": "Acme 2", "none": ""}
        vms = {name: Instance.objects.create(compute=self.vm.compute, name=name, uuid=f"{n}0000000-0000-0000-0000-000000000000", vm_group=path)
               for n, (name, path) in enumerate(paths.items())}
        vms["far"] = Instance.objects.create(compute=elsewhere, name="far", uuid="90000000-0000-0000-0000-000000000000", vm_group="Acme")
        group = self.scoped("operators", "Virtual machine operator", vm_groups=[[cluster.pk, "Acme"]])

        def seen():
            by_rule = {name for name, vm in vms.items() if self.rights(vm)}
            self.assertEqual(by_rule, {vm.name for vm in visible_vms(self.fresh())})
            return by_rule

        self.assertEqual(seen(), {"in", "nested"})
        GroupInventory.rename_vm_group(cluster, "Acme", "Customers / Acme")
        self.assertEqual(GroupInventory.objects.get(group=group).vm_groups, [[cluster.pk, "Customers / Acme"]])
        Instance.objects.filter(pk=vms["nested"].pk).update(vm_group="Customers / Acme / Web")
        vms["nested"].refresh_from_db()
        self.assertEqual(seen(), {"nested"})
        GroupInventory.rename_vm_group(cluster, "Customers", None)
        self.assertEqual(seen(), set())

    def test_an_inventory_taken_away_gives_the_groups_permissions_on_given_vms(self):
        group = self.scoped("operators", "Virtual machine operator", everything=True)
        self.assertFalse(group.permissions.exists())
        group.inventory.delete()
        self.assertTrue(group.permissions.filter(codename="power_instances").exists())
        self.assertIsNone(self.rights())

    def test_a_renamed_site_stays_chosen_and_a_deleted_one_does_not(self):
        group = self.scoped("operators", "Virtual machine operator", sites=[["Acme", "Lund"], ["", "Lund"]])
        GroupInventory.rename_sites(lambda org, site: (org, "Kiruna") if org else None)
        self.assertEqual(GroupInventory.objects.get(group=group).sites, [["Acme", "Kiruna"]])

    def test_a_vm_that_disappears_and_returns_is_still_in_the_inventory(self):
        group = self.scoped("operators", "Virtual machine operator", instances=[self.vm])
        _bury(self.vm)
        compute, name, uuid = self.vm.compute, self.vm.name, self.vm.uuid
        self.vm.delete()
        back = Instance.objects.create(compute=compute, name=name, uuid=uuid)
        _restore(back)
        self.assertEqual(list(group.inventory.instances.all()), [back])

    def test_a_right_on_one_vm_is_on_no_other(self):
        self.user.user_permissions.add(Permission.objects.get(codename="view_instances"))
        self.assertEqual(self.rights(), set())
        UserInstance.objects.create(user=self.user, instance=self.vm, **dict.fromkeys(VM_FLAGS, True))
        self.assertEqual((self.rights(), self.rights(self.other)), (FLAG_RIGHTS, set()))

    def test_rights_that_need_another(self):
        given = UserInstance.objects.create(user=self.user, instance=self.vm, is_details=False, is_power=False, is_console=False,
                                            is_vnc=True, is_snapshot=True, is_backup=True, is_clone=True)
        self.assertEqual(self.rights(), set())
        given.is_change = True
        given.save()
        self.assertEqual(self.rights(), {"change", "snapshot", "backup", "clone"})
        given.is_console = True
        given.save()
        self.assertEqual(self.rights(), {"change", "snapshot", "backup", "clone", "console", "console_settings"})

    def test_a_template_is_edited_by_template_editors(self):
        Instance.objects.filter(pk=self.vm.pk).update(is_template=True)
        self.vm.refresh_from_db()
        UserInstance.objects.create(user=self.user, instance=self.vm, **dict.fromkeys(VM_FLAGS, True))
        self.assertEqual(self.rights(), {"details", "media", "power", "console", "clone"})
        self.user.groups.add(Group.objects.get(name="Template editors"))
        self.assertEqual(self.rights(), {"details", "media", "power", "console", "clone", "change", "delete", "snapshot", "edit_templates"})

    def test_the_lists_offer_only_what_the_user_may_do(self):
        from unittest.mock import MagicMock

        from django.template import Context, Template

        self.vm.info = [1, 0, 0, 1]
        given = UserInstance.objects.create(user=self.user, instance=self.vm, is_power=False)

        def labels():
            shown = Template("{% include 'instance_actions.html' %}").render(
                Context({"instance": self.vm, "request": MagicMock(user=self.fresh())}))
            return html.fromstring(f"<div>{shown}</div>").xpath("//button/@aria-label")

        self.assertEqual(labels(), ["Console"])
        UserInstance.objects.filter(pk=given.pk).update(is_console=False)
        self.assertEqual(labels(), [])
        UserInstance.objects.filter(pk=given.pk).update(is_power=True)
        self.assertEqual(labels(), ["Shut down", "More actions"])

    def test_a_blocked_user_has_no_rights(self):
        UserInstance.objects.create(user=self.user, instance=self.vm)
        self.user.is_active = False
        self.user.save()
        self.assertIsNone(self.rights())

    def test_the_quota_counts_only_the_vms_given_to_the_user(self):
        UserAttributes.objects.create(user=self.user, max_cpus=1)
        self.assertEqual(check_user_quota(self.user, 0, 4, 0, 0, vm=self.other), "")
        UserInstance.objects.create(user=self.user, instance=self.vm)
        self.assertTrue(check_user_quota(self.user, 0, 4, 0, 0, vm=self.vm))


class RolePagesTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("rp-admin", "rp@example.com", "x")
        self.client.force_login(self.admin)

    def pk(self, codename):
        return Permission.objects.get(codename=codename, content_type__model="permissionset").pk

    def test_a_role_is_made_changed_and_deleted(self):
        Logs.objects.all().delete()
        self.client.post(reverse("admin:role_create"), {"name": "starters", "permissions": [self.pk("power_instances")]})
        role = Role.objects.get(name="starters")
        self.assertContains(self.client.get(reverse("admin:role_list")), "Start and stop virtual machines")
        group = Group.objects.create(name="g")
        group.roles.add(role)
        url = reverse("admin:role_update", args=[role.pk])
        page = html.fromstring(self.client.get(url).content)
        self.assertEqual(page.xpath("//input[@name='permissions'][@checked]/@value"), [str(self.pk("power_instances"))])
        self.assertRedirects(self.client.post(url, {"name": "starters", "permissions": [self.pk("clone_instances")],
                                                    "seen": page.xpath("//input[@name='seen']/@value")[0]}), reverse("admin:role_list"))
        self.assertEqual([p.codename for p in group.permissions.all()], ["clone_instances"])
        self.client.post(reverse("admin:role_delete", args=[role.pk]))
        self.assertFalse(Role.objects.filter(name="starters").exists() or group.permissions.exists())
        self.assertEqual(list(Logs.objects.order_by("pk").values_list("message", flat=True)),
                         ["Role starters: add", "Role starters: change permissions", "Role starters: delete"])

    def test_a_role_form_opened_before_another_change_is_refused(self):
        role = Role.objects.create(name="r")
        seen = form_seen(snapshot(role))
        role.permissions.add(self.pk("power_instances"))
        response = self.client.post(reverse("admin:role_update", args=[role.pk]), {"name": "r", "seen": seen}, follow=True)
        self.assertContains(response, "r was changed meanwhile")
        self.assertEqual(role.permissions.count(), 1)

    def test_a_groups_inventory_is_chosen_changed_and_taken_away(self):
        import json

        host = Compute.objects.create(name="rp-inv", hostname="127.0.0.1:1", login="", password="", type=1)
        vm = Instance.objects.create(compute=host, name="rp-chosen", uuid="55555555-0000-0000-0000-000000000000")
        group = Group.objects.create(name="g")
        url = reverse("admin:group_update", args=[group.pk])

        def save(**data):
            return self.client.post(url, {"name": "g", "seen": self.client.get(url).context["seen"], **data})

        site = json.dumps(("", "Default"))
        self.assertContains(save(scope="chosen"), "Choose at least one site, cluster, VM group or virtual machine")
        self.assertEqual(save(scope="chosen", sites=[site], instances=[vm.pk]).status_code, 302)
        inventory = GroupInventory.objects.get(group=group)
        self.assertEqual((inventory.sites, list(inventory.instances.all())), ([["", "Default"]], [vm]))
        Instance.objects.filter(pk=vm.pk).update(vm_group="Acme / Web")
        cluster = Cluster.objects.get(name=host.cluster)
        page = html.fromstring(self.client.get(url).content)
        folders = page.xpath("//input[@name='instances']/ancestor::details/summary/label/input[@name='vm_groups']/@value")
        self.assertEqual(folders, [json.dumps((cluster.pk, path)) for path in ("Acme", "Acme / Web")])
        self.assertEqual(page.xpath("//input[@name='vm_groups']/@value"),
                         [json.dumps((cluster.pk, path)) for path in ("Acme", "Acme / Web")])
        save(scope="chosen", sites=[site], instances=[vm.pk], vm_groups=[json.dumps((cluster.pk, "Acme"))])
        self.assertEqual(GroupInventory.objects.get(group=group).vm_groups, [[cluster.pk, "Acme"]])
        page = html.fromstring(self.client.get(url).content)
        self.assertEqual(page.xpath("//input[@name='sites'][@checked]/@value"), [site])
        self.assertEqual(page.xpath("//input[@name='instances'][@checked]/@value"), [str(vm.pk)])
        self.assertContains(self.client.get(reverse("admin:group_list")), "rp-chosen")
        save(scope="everything")
        inventory.refresh_from_db()
        self.assertEqual((inventory.everything, inventory.sites, inventory.instances.count()), (True, [], 0))
        save(scope="given")
        self.assertFalse(GroupInventory.objects.filter(group=group).exists())
        self.assertIn("Group g: change inventory", Logs.objects.values_list("message", flat=True))

    def test_a_group_is_given_roles_and_members(self):
        member, role = users("rp-member"), Role.objects.get(name="Virtual machine administrator")
        self.client.post(reverse("admin:group_create"), {"name": "Virtual Machine Admin", "roles": [role.pk], "users": [member.pk]})
        member = get_user_model().objects.get(pk=member.pk)
        self.assertTrue(member.has_perm("instances.delete_instances"))
        self.assertFalse(sees_all(member))
        self.assertContains(self.client.get(reverse("admin:group_list")), "Virtual machine administrator")

    def test_the_pages_are_an_administrators(self):
        self.client.force_login(users("rp-plain"))
        role = Role.objects.first()
        for name, args in (("role_list", []), ("role_create", []), ("role_update", [role.pk]), ("role_delete", [role.pk])):
            self.assertEqual(self.client.get(reverse(f"admin:{name}", args=args)).status_code, 403)

    def test_a_role_given_on_one_vm(self):
        compute = Compute.objects.create(name="rp-host", hostname="127.0.0.1:1", login="", password="", type=1)
        vm = Instance.objects.create(compute=compute, name="rp-vm", uuid="33333333-0000-0000-0000-000000000000")
        add = reverse("instances:add_owner", args=[vm.pk])
        first, second = users("rp-one"), users("rp-two")
        self.client.post(add, {"user_id": first.pk, "role": f"role-{Role.objects.get(name='Virtual machine administrator').pk}"})
        self.client.post(add, {"user_id": second.pk, "role": "viewer"})  # a VM may always have more than one
        self.assertEqual(set(vm_rights(first, vm)), FLAG_RIGHTS)
        self.assertEqual(vm_rights(second, vm), {"details"})
        self.assertEqual(self.client.post(add, {"user_id": self.admin.pk, "role": "role-999999"}).status_code, 404)

    def test_a_staff_user_from_before_roles_can_be_made_one_no_more(self):
        user = users("rp-staff")
        url = reverse("admin:user_update", args=[user.pk])
        self.assertNotIn("is_staff", self.client.get(url).context["user_form"].fields)
        user.is_staff = True
        user.save()
        page = self.client.get(url)
        self.assertIn("is_staff", page.context["user_form"].fields)
        self.client.post(url, {"username": user.username, "is_active": "on", "seen": page.context["seen"], "max_instances": 1,
                               "max_cpus": 1, "max_memory": 1, "max_disk_size": 1, "max_backup_size": 0})
        user.refresh_from_db()
        self.assertFalse(user.is_staff)


class UserManagerTests(TestCase):
    """accounts.manage_users makes no superuser of its holder: they reach nobody with more than they have."""

    def setUp(self):
        self.manager = users("um-manager")
        self.manager.groups.add(Group.objects.get(name="Panel administrators"))
        self.manager = get_user_model().objects.get(pk=self.manager.pk)
        self.client.force_login(self.manager)
        self.plain, self.vm_admin, self.root = users("um-plain"), users("um-vmadmin"), users("um-root")
        self.vm_admin.groups.add(Group.objects.get(name="Virtual machine administrators"))
        get_user_model().objects.filter(pk=self.root.pk).update(is_superuser=True)

    def post(self, name, user, **data):
        return self.client.post(reverse(f"admin:{name}", args=[user.pk]), data)

    def test_whom_they_manage(self):
        extra = users("um-extra")
        extra.user_permissions.add(Permission.objects.get(codename="view_instances"))
        staff = get_user_model().objects.create_user("um-staff", is_staff=True)
        self.root.refresh_from_db()
        self.assertEqual([manages(self.manager, user) for user in (self.plain, self.vm_admin, self.root, extra, staff, self.manager)],
                         [True, False, False, False, False, False])
        for user in (self.vm_admin, self.root, self.manager):
            for name in ("user_update", "user_update_password", "user_delete", "user_block", "user_unblock"):
                with self.subTest(user=user.username, page=name):
                    self.assertEqual(self.post(name, user, password1="Abc-12345x", password2="Abc-12345x").status_code, 403)
            for name in ("account", "admin_unlock", "admin_reset_otp", "admin_email_otp"):
                url = reverse(f"accounts:{name}", args=[user.pk])
                self.assertEqual((self.client.get(url) if name == "account" else self.client.post(url)).status_code, 403)
        self.assertRedirects(self.post("user_block", self.plain), reverse("admin:user_list"))

    def test_what_they_give(self):
        self.assertEqual({g.name for g in Group.objects.all() if gives_group(self.manager, g)}, {"Users", "Panel administrators"})
        page = self.client.get(reverse("admin:user_create"))
        self.assertEqual(set(page.context["user_form"].fields) & {"is_superuser", "is_staff", "user_permissions"}, set())
        data = {"username": "um-new", "password": "Raw-Passw0rd-in", "is_active": "on", "is_superuser": "on", "is_staff": "on",
                "user_permissions": [Permission.objects.get(codename="view_instances").pk],
                "max_instances": 1, "max_cpus": 1, "max_memory": 1, "max_disk_size": 1, "max_backup_size": 0}
        admins, plain = (Group.objects.get(name=n) for n in ("Virtual machine administrators", "Users"))
        self.client.post(reverse("admin:user_create"), data | {"groups": [admins.pk]})
        self.assertFalse(get_user_model().objects.filter(username="um-new").exists())
        self.client.post(reverse("admin:user_create"), data | {"groups": [plain.pk]})
        new = get_user_model().objects.get(username="um-new")
        self.assertEqual((new.is_superuser, new.is_staff, list(new.groups.all())), (False, False, [plain]))
        self.assertFalse(new.user_permissions.filter(codename="view_instances").exists())

    def test_each_page_needs_its_permission_and_shows_only_ones_own(self):
        pages = {"manage_settings": "appsettings", "manage_users": "admin:user_list", "read_logs": "admin:logs",
                 "manage_tags": "admin:tag_list", "manage_panel_backup": "vmbackups:panel", "view_health": "admin:health"}
        self.client.force_login(self.plain)
        for codename, page in pages.items():
            self.plain.user_permissions.set([Permission.objects.get(codename=codename)])
            for other in pages.values():
                with self.subTest(codename, page=other):
                    response = self.client.get(reverse(other))
                    self.assertEqual(response.status_code, 200 if other == page else 403)
                    if other == page:
                        tabs = html.fromstring(response.content).xpath("//nav[@aria-label='Administration']//a[@data-section]/@href")
                        self.assertEqual(tabs, [reverse(page), reverse("notify:targets"), reverse("patches:settings")] if page == "appsettings" else [reverse(page)])
        for page in ("admin:group_list", "admin:role_list", "admin:group_create"):
            self.client.force_login(self.manager)
            self.assertEqual(self.client.get(reverse(page)).status_code, 403)


class RolesMigrationTests(TransactionTestCase):
    """0021 on what a panel had: groups' permissions, VM roles, users' own."""

    def test_nobody_gains_or_loses_a_permission(self):
        before = [("accounts", "0019_language"), ("instances", "0029_snapshot_warning")]
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(
            [node for node in MigrationExecutor(connection).loader.graph.leaf_nodes()]))
        MigrationExecutor(connection).migrate(before)
        old = MigrationExecutor(connection).loader.project_state(before).apps
        User, OldGroup, OldPermission, VMRole = (old.get_model(*m) for m in (
            ("auth", "User"), ("auth", "Group"), ("auth", "Permission"), ("accounts", "VMRole")))
        OldGroup.objects.all().delete()
        user = User.objects.create(username="mi-user", is_staff=True)
        snapshots, monitor = (OldPermission.objects.get(codename=c) for c in ("snapshot_instances", "monitor_hosts"))
        user.user_permissions.add(monitor)
        ops = OldGroup.objects.create(name="Ops")
        ops.permissions.add(snapshots)
        ops.user_set.add(user)
        OldGroup.objects.create(name="Technicians")
        users_group = OldGroup.objects.create(name="Users")  # one's own of a default's name
        users_group.permissions.add(monitor)
        base = VMRole.objects.create(name="Ops", is_power=True)
        VMRole.objects.create(name="child", parent=base, is_console=True)
        MigrationExecutor(connection).migrate([("accounts", "0024_new_vm_permissions")])

        user = get_user_model().objects.get(username="mi-user")
        self.assertEqual(user.get_all_permissions(), {"instances.snapshot_instances", "accounts.monitor_hosts"})
        self.assertTrue(user.is_staff)

        def codenames(role):
            return {p.codename for p in Role.objects.get(name=role).permissions.all()}

        self.assertEqual(codenames("child"), {"details_instances", "power_instances", "console_instances"})
        self.assertEqual(codenames("Ops"), {"details_instances", "power_instances"})  # the VM role's name; the group's is another
        self.assertEqual(codenames("Ops (2)"), {"snapshot_instances"})
        self.assertEqual([r.name for r in Group.objects.get(name="Ops").roles.all()], ["Ops (2)"])
        self.assertEqual([r.name for r in Group.objects.get(name="Users").roles.all()], ["Users"])
        self.assertEqual({p.codename for p in Group.objects.get(name="Users").permissions.all()}, {"monitor_hosts"})
        self.assertTrue(Group.objects.filter(name="Technicians").exists())  # a panel in use keeps its groups
        self.assertEqual(Group.objects.get(name="Virtual machine administrators").user_set.count(), 0)

    def test_the_migration_writes_the_codes_permissions(self):
        filled = import_module("accounts.migrations.0021_fill_roles").PERMISSIONS
        for app, rows in filled.items():
            later = import_module("accounts.migrations.0024_new_vm_permissions").NEW if app == "instances" else {}
            self.assertEqual(rows | later, {codename: str(name) for codename, name in
                                            apps.get_model(app, "PermissionSet")._meta.permissions})
