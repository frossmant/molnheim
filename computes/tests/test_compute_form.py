"""The host form: it adds hosts reached over SSH, changes the panel's own machine, and tells when the host saved cannot be reached."""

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
        data = placed(name="kvm1", hostname="192.0.2.1", placement=Cluster.default().pk)
        self.client.post(change, data)
        host.refresh_from_db()
        self.assertEqual((host.placement, host.type), (str(Cluster.default()), 2))
        self.assertTrue(Logs.objects.filter(message__contains="placement Acme / North / A").exists())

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

    def test_a_host_that_does_not_answer_is_saved_with_a_warning(self):
        response = self.add()
        self.assertTrue(Compute.objects.filter(name="kvm1").exists())
        self.assertContains(response, "The host was saved, but the panel cannot connect to it: unreachable")

    def test_it_takes_an_ssh_user(self):
        page = self.add(login="")
        self.assertFalse(Compute.objects.filter(name="kvm1").exists())
        self.assertContains(page, "SSH user")

    def test_the_panels_own_machine_keeps_its_socket(self):
        host = Compute.objects.create(name="own", hostname="localhost", type=4)
        change = reverse("compute_update", args=[host.pk])
        page = self.client.get(change)
        self.assertNotContains(page, 'name="hostname"')
        self.assertNotContains(page, 'id="find-bmc"')
        self.client.post(change, {"name": "own", "details": "here", "placement": Cluster.default().pk})
        host.refresh_from_db()
        self.assertEqual((host.type, host.hostname, host.details), (4, "localhost", "here"))
        self.client.patch(f"/api/v1/computes/{host.pk}/", {"type": 2}, content_type="application/json")
        host.refresh_from_db()
        self.assertEqual(host.type, 4)

    def test_the_api_adds_ssh_hosts_only(self):
        data = {"datacenter": "Default", "name": "kvm2", "hostname": "192.0.2.2", "login": "root"}
        self.assertEqual(self.client.post("/api/v1/computes/", {**data, "type": 1}, content_type="application/json").status_code, 400)
        made = self.client.post("/api/v1/computes/", data, content_type="application/json")
        self.assertEqual((made.status_code, made.json()["type"]), (201, 2))
