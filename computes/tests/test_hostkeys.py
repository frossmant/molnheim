"""Letting the panel in on a host: its command, and the host's key, which is trusted only as it was shown."""
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import signing
from django.test import TestCase
from django.urls import reverse

from computes import hostkeys
from logs.models import Logs

ED = "AAAAC3NzaC1lZDI1NTE5AAAAIJ1xT5nq2Tn1hB0rQ7u4xQm2oQb1o0i7r4y9s8K3b0aZ"
OTHER = "AAAAC3NzaC1lZDI1NTE5AAAAIC2vG0b1mJ3r8n5Hq6d7L4p9s0T1u2V3w4X5y6Z7a8b9"
THIRD = "AAAAC3NzaC1lZDI1NTE5AAAAIAAgHk9mJ3r8n5Hq6d7L4p9s0T1u2V3w4X5y6Z7a8bA"
CONFIG = "hostname 192.0.2.9\nport 22\n"


class HostKeyTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("hk", "hk@example.com", "pw"))
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(hostkeys, "folder", return_value=self.home))
        self.shown, self.config = f"192.0.2.9 ssh-ed25519 {ED}\n", CONFIG
        real = hostkeys._tool

        def tool(*words):
            said = {"ssh": self.config, "ssh-keyscan": self.shown}.get(words[0])
            return real(*words) if said is None else SimpleNamespace(stdout=said, returncode=0)

        self.enterContext(patch.object(hostkeys, "_tool", side_effect=tool))
        self.known = self.home / "known_hosts"

    def ask(self, **data):
        return self.client.post(reverse("host_key"), {"hostname": "192.0.2.9", **data}).json()

    def test_a_key_is_shown_then_trusted_as_it_was_shown(self):
        self.known.write_text("192.0.2.1 ssh-ed25519 " + OTHER)  # without a line's end
        first = self.ask()
        self.assertEqual((first["ok"], first["state"], first["compare"]), (True, "new", "ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub"))
        self.assertTrue(first["fingerprint"].startswith("SHA256:"))
        self.assertNotIn(ED, self.known.read_text())
        self.shown = f"192.0.2.9 ssh-ed25519 {OTHER}\n"  # another answers meanwhile: what was approved is written
        self.assertTrue(self.ask(trust=first["trust"])["ok"])
        self.assertEqual(self.known.read_text().splitlines(), [f"192.0.2.1 ssh-ed25519 {OTHER}", f"192.0.2.9 ssh-ed25519 {ED}"])
        self.assertTrue(Logs.objects.filter(message__contains=first["fingerprint"]).exists())
        self.shown = f"192.0.2.9 ssh-ed25519 {ED}\n"
        again = self.ask()
        self.assertEqual((again["state"], "trust" in again), ("known", False))

    def test_a_changed_key_is_replaced_only_as_both_were_shown(self):
        self.known.write_text(f"192.0.2.1 ssh-ed25519 {ED}\n192.0.2.9 ssh-ed25519 {OTHER}\n")
        found = self.ask()
        self.assertEqual((found["ok"], found["state"], "trust" in found, len(found["old"])), (False, "changed", False, 1))
        self.assertNotIn(found["fingerprint"], found["old"][0])
        self.assertFalse(self.ask(trust=found["replace"])["ok"])  # not taken for a new one
        self.known.write_text(f"192.0.2.9 ssh-ed25519 {THIRD}\n")  # changed by another administrator meanwhile
        self.assertFalse(self.ask(trust=found["replace"], replace="1")["ok"])
        self.known.write_text(f"192.0.2.1 ssh-ed25519 {ED}\n192.0.2.9 ssh-ed25519 {OTHER}\n")
        self.assertTrue(self.ask(trust=found["replace"], replace="1")["ok"])
        self.assertEqual(self.known.read_text().splitlines(), [f"192.0.2.1 ssh-ed25519 {ED}", f"192.0.2.9 ssh-ed25519 {ED}"])
        self.assertTrue(Logs.objects.filter(message__contains=" in place of SHA256:").exists())

    def test_a_forged_approval_is_refused(self):
        self.known.write_text(f"192.0.2.9 ssh-ed25519 {OTHER}\n")
        refused = self.ask(trust=signing.dumps(f"192.0.2.9 ssh-ed25519 {ED}", salt=hostkeys.SALT))
        self.assertFalse(refused["ok"])
        self.assertNotIn(ED, self.known.read_text())

    def test_what_was_not_shown_is_not_trusted(self):
        self.assertFalse(self.ask(trust="192.0.2.9 ssh-ed25519 " + ED)["ok"])
        self.assertFalse(self.known.exists())

    def test_a_host_behind_another_or_silent(self):
        self.config = CONFIG + "proxyjump gate\n"
        self.assertIn("known_hosts by hand", self.ask()["text"])
        self.config, self.shown = "hostname 192.0.2.9\nport 2222\n", ""
        self.assertIn("No SSH server", self.ask()["text"])
        self.shown = f"[192.0.2.9]:2222 ssh-ed25519 {ED}\n"
        self.assertTrue(self.ask(trust=self.ask()["trust"])["ok"])
        self.assertEqual(self.known.read_text(), f"[192.0.2.9]:2222 ssh-ed25519 {ED}\n")
        self.assertFalse(self.ask(hostname="-oProxyCommand=x")["ok"])

    def test_the_form_has_the_command(self):
        page = reverse("add_host")
        self.assertContains(self.client.get(page), "has no public key of its own")
        (self.home / "id_ed25519.pub").write_text(f"ssh-ed25519 {ED} molnheim\n")
        self.assertContains(self.client.get(page), f"grep -qF {ED} ~/.ssh/authorized_keys")
        self.assertContains(self.client.get(page), "ssh-ed25519 " + ED + " molnheim")
        self.client.force_login(get_user_model().objects.create_user("plain"))
        self.assertNotEqual(self.client.post(reverse("host_key"), {"hostname": "x"}).status_code, 200)
