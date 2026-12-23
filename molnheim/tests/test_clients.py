from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import Group, Permission, User
from django.core.exceptions import PermissionDenied
from django.test import TestCase
from django.urls import get_resolver
from rest_framework.test import APIClient

from accounts.models import ApiToken, UserInstance
from computes.models import Compute
from instances.jobs import StartVM
from instances.states import allowed_actions
from instances.views import get_instance
from instances.models import HostSample, Instance, PowerSchedule
from molnheim.features import ADMIN, USER, catalog


class ClientTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser("clientadmin", "client@example.com", "x")
        self.user = User.objects.create_user("clientuser")
        self.host = Compute.objects.create(name="private-host", hostname="192.0.2.1", type=4, login="root", password="hidden")
        self.vm = Instance.objects.create(compute=self.host, name="private-vm", uuid="00000000-0000-4000-8000-000000000001")
        HostSample.objects.create(compute=self.host, online=True, cpu=27, hardware={"tuned": "virtual-host"})
        self.base = f"/api/v1/computes/{self.host.pk}/"
        self.manage = f"/api/v1/instances/{self.vm.pk}/management/"
        self.app = APIClient(enforce_csrf_checks=True)
        self.login(self.user)

    def login(self, user):
        _, token = ApiToken.objects.create(user, name="test", https_only=True)
        self.app.credentials(HTTP_AUTHORIZATION="Token " + token)

    def get(self, url):
        return self.app.get(url, secure=True)

    def post(self, url, data):
        return self.app.post(url, data, secure=True, format="json")

    def test_isolation(self):
        self.assertNotContains(self.get("/api/v1/dashboard/"), "private")
        for path in ["history/", "hardware/", "live/"]:
            self.assertEqual(self.get(self.base + path).status_code, 403)
        self.assertEqual(self.get(self.manage).status_code, 403)
        UserInstance.objects.create(user=self.user, instance=self.vm)
        data = self.get("/api/v1/dashboard/").json()
        self.assertEqual(data["vms"][0]["name"], self.vm.name)
        self.assertNotIn("hosts", data)

    @patch("computes.live.read_sample", return_value={"cpu": 12, "uptime": timedelta(seconds=42)})
    @patch("computes.hardware.enabled", return_value=True)
    def test_monitoring(self, enabled, live):
        self.login(self.admin)
        self.assertEqual(self.get("/api/v1/dashboard/").json()["hosts"][0]["sample"]["cpu"], 27)
        self.assertEqual(self.get(self.base + "history/").json()["samples"][0]["cpu"], 27)
        self.assertEqual(self.get(self.base + "history/?hours=0").status_code, 400)
        self.assertEqual(self.get(self.base + "hardware/").json()["sample"]["hardware"]["tuned"], "virtual-host")
        self.assertEqual(self.get(self.base + "live/").json()["uptime_seconds"], 42)
        self.assertEqual(self.get("/api/v1/diagnostics/")["Content-Type"], "application/zip")

    def test_profile(self):
        self.login(self.admin)
        self.assertEqual(self.post(self.manage, {"action": "save", "keep": 3}).status_code, 400)
        self.assertEqual(self.post(self.manage, {"action": "save", "keep": 3, "cloud": "", "notes": "Test"}).status_code, 200)
        self.assertEqual(self.get(self.manage).json()["notes"], "Test")
        action = {"action": "schedule", "due": "2099-01-02T03:04", "daily": False, "power": "start"}
        self.assertEqual(self.post(self.manage, action).status_code, 200)
        job = PowerSchedule.objects.get()
        self.assertFalse(job.daily)
        self.assertEqual(self.post(self.manage, {"action": "cancel", "schedule": job.pk}).status_code, 200)
        self.assertFalse(PowerSchedule.objects.exists())

    def test_features(self):
        base = "/api/v1/features/"
        self.assertEqual({e["name"] for e in catalog(get_resolver().url_patterns, ADMIN | USER)}, ADMIN | USER)
        self.assertNotContains(self.get(base), "admin:health")
        self.assertEqual(self.get(base + "admin/health/").status_code, 404)
        self.assertIn(self.get(base + f"instances/{self.vm.pk}/status/").status_code, (403, 404))
        self.assertEqual(self.post(base + "instances/bulk_power/", {"vm": [], "action": "bad"}).status_code, 400)
        self.login(self.admin)
        for route in ["accounts/api_token/create/", "accounts/pair/", "api/v1/auth/device/"]:
            self.assertEqual(self.post(base + route, {}).status_code, 404)
        result = self.get(base + "admin/groups/")
        self.assertNotContains(result, "csrfmiddlewaretoken")
        self.assertIn("tables", result.json())

    def test_feature_change_and_csrf(self):
        url = f"/api/v1/features/instances/{self.vm.pk}/add_owner/"
        fields = {"user_id": self.user.pk, "role": "viewer"}
        self.assertEqual(self.post(url, fields).status_code, 404)
        browser = APIClient(enforce_csrf_checks=True)
        browser.force_login(self.admin)
        self.assertEqual(browser.post(url, fields, secure=True).status_code, 403)
        self.login(self.admin)
        self.assertEqual(self.post(url, fields).status_code, 200)
        grant = UserInstance.objects.get(instance=self.vm, user=self.user)
        self.assertFalse(grant.is_console or grant.is_power)

    def test_group_scope_and_revocation(self):
        role = Group.objects.create(name="Monitoring")
        role.permissions.add(Permission.objects.get(codename="monitor_hosts"))
        self.user.groups.add(role)
        self.assertEqual(self.get(self.base + "history/").status_code, 200)
        data = self.get("/api/v1/dashboard/").json()
        self.assertIn("hosts", data)
        self.assertNotIn("events", data)
        self.assertEqual(self.get(self.base + "live/").status_code, 403)
        self.assertEqual(self.get("/api/v1/diagnostics/").status_code, 403)
        self.client.force_login(self.user)
        self.assertContains(self.client.get("/"), "private-host")
        role.permissions.set(Permission.objects.filter(codename__in=["download_diagnostics", "view_events"]))
        self.assertEqual(self.get(self.base + "history/").status_code, 403)
        self.assertIn("events", self.get("/api/v1/dashboard/").json())
        self.assertEqual(self.get("/api/v1/diagnostics/").status_code, 200)

    def test_separate_vm_roles(self):
        vm = self.vm
        url = f"/api/v1/instances/{vm.pk}/access/"
        owner = UserInstance.objects.create(user=self.user, instance=vm, is_details=False, is_power=False, is_console=False)
        self.assertFalse(any(self.get(url).json().values()))
        self.assertEqual(self.post(f"/api/v1/features/instances/{vm.pk}/poweron/", {}).status_code, 403)
        self.assertEqual(allowed_actions(self.user, vm, 1), set())
        owner.is_console = True
        owner.save()
        self.assertEqual(allowed_actions(self.user, vm, 1), {"console"})
        self.assertTrue(self.get(url).json()["console"])
        with self.assertRaises(PermissionDenied):
            StartVM().validate(self.user, {"instance": vm.pk})
        owner.is_console, owner.is_power = False, True
        owner.save()
        self.assertNotIn("console", allowed_actions(self.user, vm, 1))
        self.assertTrue(self.get(url).json()["power"])
        StartVM().validate(self.user, {"instance": vm.pk})
        owner.is_power, owner.is_change = False, True
        owner.save()
        self.assertEqual(get_instance(self.user, vm.pk, "mutate"), vm)
        self.assertTrue(self.get(url).json()["change"])
        with self.assertRaises(PermissionDenied):
            StartVM().validate(self.user, {"instance": vm.pk})
