"""The compute forms: each saves its own kind of compute, keeps a password
as typed, and tells when the host saved cannot be reached."""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from computes.models import Cluster, Compute
from computes.tests.fakes import no_host_answers, placed
from logs.models import Logs


class ComputeFormTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("cf-admin", "cf@example.com", "pw"))
        no_host_answers(self)

    def add(self, **data):
        return self.client.post(reverse("add_host"), placed(**{"name": "kvm1", "hostname": "192.0.2.1", **data}), follow=True)

    def test_a_kind_there_is_not_is_refused(self):
        for kind in (99, 4, ""):  # 4: the panel's own machine, of hosts added before alone
            self.add(type=kind)
            self.assertFalse(Compute.objects.filter(name="kvm1").exists())

    def test_a_host_goes_where_its_cluster_is(self):
        cluster = Cluster.objects.create(customer="Acme", datacenter="North", name="A")
        page = self.client.get(reverse("add_host"), {"customer": "Acme"})
        self.assertEqual((page.context["organization"], page.context["site"]), ("Acme", "North"))
        self.add(placement="")
        self.assertFalse(Compute.objects.filter(name="kvm1").exists())
        self.add(placement=cluster.pk)
        host = Compute.objects.get(name="kvm1")
        self.assertEqual((host.customer, host.datacenter, host.cluster), ("Acme", "North", "A"))
        change = reverse("compute_update", args=[host.pk])
        data = placed(name="kvm1", hostname="192.0.2.1", password="", placement=Cluster.default().pk)
        self.client.post(change, data)
        host.refresh_from_db()
        self.assertEqual((host.placement, host.password), (str(Cluster.default()), "pw"))
        self.assertTrue(Logs.objects.filter(message__contains="placement Acme / North / A").exists())

    def test_another_connection_type_leaves_what_it_does_not_have(self):
        self.add()
        host = Compute.objects.get(name="kvm1")
        self.client.post(reverse("compute_update", args=[host.pk]), placed(name="kvm1", hostname="192.0.2.1", type=2, login="root", password="x"))
        host.refresh_from_db()
        self.assertEqual((host.type, host.login, host.password), (2, "root", ""))

    def test_beside_the_list_the_form_closes_when_it_is_saved(self):
        page = reverse("add_host") + "?panel=1"
        shown = self.client.get(page)
        self.assertEqual(shown["X-Frame-Options"], "SAMEORIGIN")
        self.assertNotContains(shown, "molnheim-nav")
        sent = {"headers": {"referer": "http://testserver" + page}}
        refused = self.client.post(page, placed(name="", hostname="192.0.2.1"), **sent)
        self.assertEqual(refused["X-Frame-Options"], "SAMEORIGIN")
        self.assertContains(refused, 'id="host-form"')
        self.assertContains(self.client.post(page, placed(name="kvm1", hostname="192.0.2.1"), **sent), "panel_done.js")
        self.assertTrue(Compute.objects.filter(name="kvm1").exists())

    def test_a_password_keeps_its_spaces(self):
        self.add(password=" pass phrase ")
        self.assertEqual(Compute.objects.get(name="kvm1").password, " pass phrase ")
        compute = Compute.objects.get(name="kvm1")
        self.client.patch(f"/api/v1/computes/{compute.id}/", {"password": " other "}, content_type="application/json")
        compute.refresh_from_db()
        self.assertEqual(compute.password, " other ")

    def test_a_host_that_does_not_answer_is_saved_with_a_warning(self):
        response = self.add()
        self.assertTrue(Compute.objects.filter(name="kvm1").exists())
        self.assertContains(response, "The host was saved, but the panel cannot connect to it: unreachable")
