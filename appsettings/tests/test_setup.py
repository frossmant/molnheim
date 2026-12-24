"""The setup checklist, and the hosts whose hardware is read."""
import importlib
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import Passkey
from appsettings.models import AppSettings, PanelBackup
from computes.models import Compute
from operations.models import NotifyTarget, WorkerLease
from vmbackups.models import BackupPolicy, BackupTarget


class SetupTests(TestCase):
    def setUp(self):
        self.root = User.objects.create_superuser("boss")
        self.client.force_login(self.root)

    def left(self):
        setup = self.client.get("/").context["setup"]
        return setup and [step["title"] for step in setup["steps"] if not step["done"]]

    def test_it_goes_when_all_is_done(self):
        self.assertEqual(len(self.left()), 7)
        host = Compute.objects.create(name="kvm1", hostname="192.0.2.1", login="u", type=2)
        self.assertIn("Watch the hosts' hardware", self.left())
        self.client.post(reverse("watch_hardware"), {"shown": host.pk, "host": host.pk})
        WorkerLease.objects.update_or_create(name="worker", defaults={"heartbeat_at": timezone.now(), "holder": "h", "host": "h"})
        Passkey.objects.create(user=self.root, name="k", credential="c")
        target = BackupTarget.objects.create(name="nas")
        BackupPolicy.objects.create(name="Nightly", target=target, time="02:00", keep=3, compute=host, owner=self.root)
        NotifyTarget.objects.create(name="mail", kind="email", config={}, events=[])
        self.assertEqual(self.left(), ["Back up Molnheim itself"])
        PanelBackup.objects.update_or_create(pk=1, defaults={"enabled": True})
        self.assertIsNone(self.left())

    def test_it_is_hidden_for_everyone_and_shown_again_in_settings(self):
        self.assertContains(self.client.get("/"), "setup-checklist")
        page = self.client.post(reverse("hide_setup"), follow=True)
        self.assertIsNone(self.left())
        self.assertEqual(AppSettings.objects.get(key="SETUP_CHECKLIST").value, "False")
        self.assertContains(page, "Settings, General shows it again.")
        self.assertContains(page, 'name="show">Undo</button>')
        self.client.post(reverse("hide_setup"), {"show": ""})
        self.assertTrue(self.left())
        self.client.post(reverse("hide_setup"))
        self.client.post(reverse("appsettings"), {"SETUP_CHECKLIST": "True", "was-SETUP_CHECKLIST": "False"})
        self.assertTrue(self.left())
        self.client.force_login(User.objects.create_user("plain"))
        self.assertNotContains(self.client.get("/"), "setup-checklist")

    def test_only_the_hosts_shown_are_changed(self):
        first, second, tcp = (Compute.objects.create(name=name, hostname=name, login="u", type=kind, watch_hardware=on)
                              for name, kind, on in (("a", 2, True), ("b", 2, True), ("c", 1, False)))
        page = self.client.get(reverse("appsettings") + "?section=monitoring")
        self.assertContains(page, f'id="watch-{first.pk}" checked')
        self.assertNotContains(page, f"watch-{tcp.pk}")
        self.client.post(reverse("watch_hardware"), {"shown": [first.pk, tcp.pk], "host": tcp.pk})
        self.assertEqual(list(Compute.objects.order_by("name").values_list("watch_hardware", flat=True)), [False, True, False])

    def test_the_hosts_of_the_environment_are_taken_over(self):
        for name, kind in (("a", 2), ("b", 2), ("c", 1)):
            Compute.objects.create(name=name, hostname=name, login="u", type=kind)
        move = importlib.import_module("computes.migrations.0028_watch_hardware").from_environment
        for value, wanted in ((" b, c", [False, True, False]), ("*", [True, True, False])):
            Compute.objects.update(watch_hardware=False)
            with patch.dict("os.environ", MOLNHEIM_HARDWARE_HOSTS=value):
                move(apps, SimpleNamespace(connection=connection))
            self.assertEqual(list(Compute.objects.order_by("name").values_list("watch_hardware", flat=True)), wanted)
