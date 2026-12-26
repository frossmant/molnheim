"""Who may change their own password is the change_password permission: new
users get it, admins may take it away, and later migrate runs keep their choice."""

import importlib
from unittest.mock import MagicMock

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from admin.forms import UserCreateForm

migration = importlib.import_module("accounts.migrations.0008_apply_show_profile_edit_password_once")


def permission():
    return Permission.objects.get(content_type__app_label="accounts", codename="change_password")


def can_change(user):
    return get_user_model().objects.get(pk=user.pk).has_perm("accounts.change_password")


class ChangePasswordPermissionTestCase(TestCase):
    def test_new_users_may_change_their_password(self):
        self.assertTrue(can_change(get_user_model().objects.create_user("new", password="pw")))

    def test_user_without_the_permission_cannot_open_the_page(self):
        user = get_user_model().objects.create_user("limited", password="pw")
        user.user_permissions.remove(permission())
        self.client.force_login(user)
        self.assertEqual(self.client.get(reverse("accounts:change_password")).status_code, 403)

    def test_what_signs_in_without_the_password_can_go_with_it(self):
        from accounts.models import ApiToken, Passkey

        user, other = (get_user_model().objects.create_user(name, password="Old-pw-4567x") for name in ("ann", "bob"))
        url = reverse("accounts:change_password")
        self.client.force_login(user)
        self.assertNotContains(self.client.get(url), "without your password")
        for owner in (user, other):
            ApiToken.objects.create(owner, name="script")
            Passkey.objects.create(user=owner, name="laptop", credential=owner.username, public_key="p")
        page = self.client.get(url)
        self.assertContains(page, "Delete my API tokens: script")
        self.assertContains(page, "Delete my passkeys: laptop")

        def change(old, new, **more):
            return self.client.post(url, {"old_password": old, "new_password1": new, "new_password2": new, **more})

        def left(owner):
            return ApiToken.objects.filter(user=owner).count(), Passkey.objects.filter(user=owner).count()

        self.assertContains(change("wrong", "New-pw-4567x", forget=["passkeys"]), 'value="passkeys" id="forget-passkeys" checked')
        change("Old-pw-4567x", "New-pw-4567x")
        self.assertEqual(left(user), (1, 1))
        change("New-pw-4567x", "New-pw-4567y", forget=["passkeys"])
        self.assertEqual(left(user), (1, 0))
        change("New-pw-4567y", "New-pw-4567z", forget=["tokens", "passkeys"])
        self.assertEqual((left(user), left(other)), ((0, 0), (1, 1)))

    def test_a_user_who_must_change_it_has_no_cancel(self):
        from accounts.models import UserAttributes

        user = get_user_model().objects.create_user("forced", password="pw")
        self.client.force_login(user)
        page = self.client.get(reverse("accounts:change_password"))
        self.assertContains(page, "your other sessions end")
        self.assertContains(page, f'href="{reverse("accounts:profile")}">Cancel')
        UserAttributes.objects.create(user=user, must_change_password=True)
        page = self.client.get(reverse("accounts:change_password"))
        self.assertContains(page, "Replace it to continue.")
        self.assertNotContains(page, f'href="{reverse("accounts:profile")}">Cancel')

    def test_a_user_without_a_local_password_cannot_change_it(self):
        user = get_user_model().objects.create_user("ldap-user")  # as django-auth-ldap makes them
        self.client.force_login(user)
        self.assertEqual(self.client.get(reverse("accounts:change_password")).status_code, 403)
        self.assertNotContains(self.client.get(reverse("accounts:profile")), reverse("accounts:change_password"))

    def test_create_form_ticks_it_and_the_admin_choice_wins(self):
        admin = get_user_model()(is_superuser=True)
        (group,) = UserCreateForm(manager=admin).fields["groups"].initial  # ticked: its role has the permission
        self.assertIn(permission(), group.permissions.all())
        form = UserCreateForm(data={"username": "unticked", "password": "Kq7-panel-pass", "is_active": True}, manager=admin)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(can_change(form.save()))

    @override_settings(SHOW_PROFILE_EDIT_PASSWORD=True)
    def test_migrate_keeps_a_removed_permission(self):
        user = get_user_model().objects.create_user("kept", password="pw")
        user.user_permissions.remove(permission())

        call_command("migrate", verbosity=0)

        self.assertFalse(can_change(user))


class ApplySettingOnceTestCase(TestCase):
    def run_migration(self):
        migration.apply_setting_once(apps, MagicMock(connection=MagicMock(alias="default")))

    def setUp(self):
        self.with_perm = get_user_model().objects.create_user("with", password="pw")
        self.without = get_user_model().objects.create_user("without", password="pw")
        self.without.user_permissions.remove(permission())

    @override_settings(SHOW_PROFILE_EDIT_PASSWORD=True)
    def test_true_grants_to_everyone(self):
        self.run_migration()
        self.assertTrue(can_change(self.with_perm) and can_change(self.without))

    @override_settings(SHOW_PROFILE_EDIT_PASSWORD=False)
    def test_false_revokes_from_everyone(self):
        self.run_migration()
        self.assertFalse(can_change(self.with_perm) or can_change(self.without))

    def test_without_the_setting_nothing_changes(self):
        with self.settings():
            from django.conf import settings

            if hasattr(settings, "SHOW_PROFILE_EDIT_PASSWORD"):
                del settings.SHOW_PROFILE_EDIT_PASSWORD
            self.run_migration()
        self.assertTrue(can_change(self.with_perm))
        self.assertFalse(can_change(self.without))
