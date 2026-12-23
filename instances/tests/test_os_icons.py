from unittest.mock import Mock, patch

from django.contrib.staticfiles import finders
from django.test import SimpleTestCase
from django.urls import reverse
from libvirt import libvirtError

from instances.os_icons import SYSTEMS, guest_icon, identify


class GuestIconTests(SimpleTestCase):
    def test_assets_and_aliases(self):
        for icon in SYSTEMS:
            self.assertTrue(finders.find(f"os/{icon}.svg"), icon)
        for label, icon in [("Red Hat Enterprise Linux 9", "redhat"), ("opensuse-leap", "opensuse"),
                            ("SLES", "suse"), ("Ubuntu 24.04", "ubuntu"), ("win11", "windows"),
                            ("mswindows", "windows"), ("MS-DOS", "dos"), ("BeOS", "beos"),
                            ("Haiku OS", "haiku"), ("Oracle Solaris 11", "solaris"), ("old", None)]:
            self.assertEqual(identify(label), icon)

    def test_agent_then_metadata_then_unknown(self):
        vm = Mock(guest_agent_ready=True, inst_xml="""<domain><metadata><libosinfo>
            <os id="http://microsoft.com/win/11"/></libosinfo></metadata></domain>""")
        vm.proxy.guest_identity.return_value = {"id": "rhel", "pretty-name": "RHEL 9"}
        self.assertTrue(guest_icon(vm)["src"].endswith("/redhat.svg"))
        vm.proxy.guest_identity.return_value = {"name": "openSUSE Leap", "version-id": "16.0", "kernel-name": "Linux"}
        self.assertEqual(guest_icon(vm)["os"], "openSUSE Leap · 16.0 · Linux")
        vm.proxy.guest_identity.side_effect = libvirtError("offline")
        self.assertTrue(guest_icon(vm)["src"].endswith("/windows.svg"))
        vm.guest_agent_ready = False
        vm.inst_xml = "<domain/>"
        self.assertEqual(guest_icon(vm), {})

    @patch("instances.activity.current_job", Mock(return_value=None))
    @patch("instances.views.get_instance")
    def test_icon_and_agent_version(self, get_instance):
        from django.test import RequestFactory
        from instances.views import osinfo

        vm = get_instance.return_value
        vm.proxy.guest_identity.return_value = {"id": "opensuse-leap"}
        request = RequestFactory().get(reverse("instances:osinfo", args=[42]), {"icon": "1"})
        request.user = Mock()
        vm.proxy.guest_agent_version.return_value = "9.2.1"
        response = osinfo(request, 42)
        self.assertContains(response, "opensuse.svg")
        self.assertContains(response, "9.2.1")
        get_instance.assert_any_call(request.user, 42, perm_type="details")
        vm.proxy.osinfo.assert_not_called()
        vm.proxy.guest_agent_version.side_effect = libvirtError("unsupported")
        self.assertContains(osinfo(request, 42), "opensuse.svg")
        vm.guest_agent_ready = False
        vm.inst_xml = "<domain/>"
        vm.proxy.guest_agent_version.reset_mock()
        self.assertNotContains(osinfo(request, 42), "agent_version")
        vm.proxy.guest_agent_version.assert_not_called()

    @patch("vrtManager.instance.agent_command")
    def test_guest_info_reads_only_version(self, command):
        from vrtManager.instance import wvmInstance

        proxy = Mock()
        command.return_value = {"version": "9.2.1", "supported_commands": []}
        self.assertEqual(wvmInstance.guest_agent_version(proxy), "9.2.1")
        command.assert_called_once_with(proxy.instance, "guest-info", timeout=2)
