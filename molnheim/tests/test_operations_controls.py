import os
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.test import Client, RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse

from admin.urls import urlpatterns
from appsettings.views import appsettings
from computes.models import Compute
from computes.ssh import trusted_host
from instances.models import Instance
from instances.utils import can_open_console
from instances.views import get_instance
from molnheim.doctor import validate
from molnheim.log_context import redact
from vrtManager.connection import CONN_SSH, CONN_TLS, wvmConnection


class Controls(SimpleTestCase):
    def test_staff_cannot_administer(self):
        request = RequestFactory().post("/")
        request.user = User(is_staff=True)
        for callback in [appsettings, *(url.callback for url in urlpatterns)]:
            with self.subTest(view=callback.__name__), patch.object(User, "has_perm", return_value=False), \
                    self.assertRaises(PermissionDenied):
                callback(request)

    def test_preflight(self):
        validate({"MOLNHEIM_COMPUTES": "one=host.example"})
        for name, value in [("PORT", "65536"), ("LOG_SIZE_MB", "0"), ("LOG_FILES", "-1"),
                            ("COMPUTES_SYNC", "yes"), ("TIMEZONE", "not/real"),
                            ("COMPUTES", "a=host,b=HOST"), ("READ_ONLY_HOSTS", "-bad")]:
            with self.subTest(name=name), self.assertRaises((ValueError, ValidationError)):
                validate({"MOLNHEIM_" + name: value})

    def test_mask(self):
        for text in ['password=sensitive', 'Authorization: Bearer sensitive', 'token=sensitive&ok=1',
                     '{"secret_key":"sensitive word"}', 'postgres://tester:sensitive@localhost',
                     '-----BEGIN OPENSSH PRIVATE KEY-----\nsensitive']:
            self.assertNotIn("sensitive", redact(text))
        self.assertEqual(redact("password changed"), "password changed")
        self.assertNotIn("sensitive", redact("Cookie: a=one; sessionid=sensitive"))

    @patch("computes.ssh.subprocess.run")
    def test_host_key(self, run):
        run.return_value.returncode = 255
        self.assertFalse(trusted_host("compute", "root"))
        self.assertIn("StrictHostKeyChecking=yes", run.call_args.args[0])

    @patch.dict(os.environ, MOLNHEIM_READ_ONLY_HOSTS="kvm01")
    def test_connection(self):
        with patch("libvirt.openReadOnly") as ro, patch("libvirt.openAuth") as auth:
            wvmConnection("KVM01.", "user", "", CONN_SSH)._open_transport()
            ro.assert_called_once()
            wvmConnection("kvm01", "user", "", CONN_TLS)._open_transport()
            self.assertEqual(auth.call_args.args[-1], 1)


class AccountControls(TestCase):
    def test_sign_out(self):
        user = User.objects.create_user("sessions-user")
        other = Client()
        unrelated = Client()
        other.force_login(user)
        unrelated.force_login(User.objects.create_user("unrelated-user"))
        self.client.force_login(user)
        url = reverse("accounts:logout_others")
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertNotIn("_auth_user_id", other.session)
        self.assertIn("_auth_user_id", unrelated.session)
        self.assertIn("_auth_user_id", self.client.session)

    @patch.dict(os.environ, MOLNHEIM_REQUIRE_HOST_KEY="1")
    @patch("computes.models.trusted_host", return_value=False)
    def test_registration(self, check):
        with self.assertRaises(ValidationError):
            Compute(name="one", hostname="kvm01", login="root", type=CONN_SSH).clean()
        check.assert_called_once()

    @patch.dict(os.environ, MOLNHEIM_READ_ONLY_HOSTS="kvm01")
    def test_inventory_only(self):
        host = Compute.objects.create(name="one", hostname="kvm01", type=CONN_SSH)
        vm = Instance.objects.create(name="vm", compute=host, uuid="c2ddc004-88fe-404d-8101-aba36872432e")
        user = User.objects.create_user("operator", is_superuser=True)
        self.assertEqual(get_instance(user, vm.pk), vm)
        self.assertFalse(can_open_console(user, vm))
        for right in ("power", "change", "delete"):
            with self.assertRaises(PermissionDenied):
                get_instance(user, vm.pk, right)
