"""The host form never shows the BMC's stored password: left empty on an edit it stays, a new one replaces it."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from computes.models import Compute
from computes.tests.fakes import no_host_answers, placed


class StoredPasswordTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("cp-admin", "cp@example.com", "pw"))
        no_host_answers(self)
        self.host = Compute.objects.create(name="cp", hostname="192.0.2.9", login="root", bmc_address="192.0.2.99", bmc_login="ADMIN", bmc_password="s3cret")
        self.url = reverse("compute_update", args=[self.host.pk])

    def edit(self, password):
        self.client.post(self.url, placed(name="cp", hostname="192.0.2.9", login="root", bmc_address="192.0.2.99", bmc_login="ADMIN", bmc_password=password))
        self.host.refresh_from_db()
        return self.host.bmc_password

    def test_an_empty_password_keeps_the_stored_one(self):
        self.assertEqual(self.edit(""), "s3cret")
        self.assertEqual(self.edit(" other "), " other ")

    def test_the_form_says_that_it_is_stored(self):
        page = self.client.get(self.url)
        self.assertContains(page, "Edit host")
        self.assertContains(page, 'placeholder="Stored, leave empty to keep"', count=1)
        self.assertNotContains(page, "s3cret")
        self.assertNotContains(self.client.get(reverse("add_host")), "Stored, leave empty to keep")

    def test_the_advanced_fields_fold_away_unless_one_is_set(self):
        opened = '<details class="border-top pt-3" open>'
        self.assertContains(self.client.get(self.url), opened)
        self.assertNotContains(self.client.get(reverse("add_host")), opened)
