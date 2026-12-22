"""Computes from the environment (computes/from_env.py): WEBVIRTCLOUD_COMPUTES adds the SSH
computes the panel does not have yet, after a migrate."""

import os
from unittest.mock import patch

from django.test import TestCase

from computes import from_env
from computes.models import Compute


class ComputesFromEnvironmentTestCase(TestCase):
    def run_hook(self, environ, plan=()):
        with patch.dict(os.environ, environ, clear=False):
            from_env.add_computes(None, plan=list(plan))

    def test_missing_computes_are_added_over_ssh(self):
        self.run_hook({"WEBVIRTCLOUD_COMPUTES": "kvm01=192.0.2.11, kvm02=kvm02.example.com"})
        rows = sorted(Compute.objects.values_list("name", "hostname", "login", "type"))
        self.assertEqual(rows, [("kvm01", "192.0.2.11", "root", 2), ("kvm02", "kvm02.example.com", "root", 2)])

    def test_existing_ones_are_left_as_they_are(self):
        Compute.objects.create(name="kvm01", hostname="198.51.100.1", login="admin", password="", type=1)
        Compute.objects.create(name="other", hostname="192.0.2.12", login="admin", password="", type=2)
        self.run_hook({"WEBVIRTCLOUD_COMPUTES": "kvm01=192.0.2.11,kvm02=192.0.2.12,kvm03=192.0.2.13",
                       "WEBVIRTCLOUD_COMPUTES_LOGIN": "wvc"})
        rows = sorted(Compute.objects.values_list("name", "hostname", "login"))
        self.assertEqual(rows, [("kvm01", "198.51.100.1", "admin"), ("kvm03", "192.0.2.13", "wvc"),
                                ("other", "192.0.2.12", "admin")])

    def test_bad_entries_add_nothing_wrong(self):
        self.run_hook({"WEBVIRTCLOUD_COMPUTES": "kvm01"})                       # not name=address
        self.run_hook({"WEBVIRTCLOUD_COMPUTES": "kvm01=192.0.2.11", "WEBVIRTCLOUD_COMPUTES_LOGIN": "-oProxy"})
        self.run_hook({"WEBVIRTCLOUD_COMPUTES": "bad=qemu+ssh://x/,ok=192.0.2.20"})
        self.assertEqual(list(Compute.objects.values_list("name", flat=True)), ["ok"])

    def test_flush_and_an_unset_variable_do_nothing(self):
        with patch.dict(os.environ, {"WEBVIRTCLOUD_COMPUTES": "kvm01=192.0.2.11"}):
            from_env.add_computes(None, plan=None)
        self.run_hook({"WEBVIRTCLOUD_COMPUTES": ""})
        self.assertFalse(Compute.objects.exists())
