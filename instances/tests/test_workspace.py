from unittest.mock import patch, PropertyMock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import VMRole
from computes.models import Compute
from instances.models import HostSample, Instance
from vmbackups.models import Backup, BackupTarget
from vmbackups.views import protection


class WorkspaceTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("reviewer", password="x")
        self.client.force_login(self.user)
        self.host = Compute.objects.create(cluster="lab", name="source", hostname="192.0.2.1", type=4)
        self.vm = Instance.objects.create(compute=self.host, name="example", uuid="00000000-0000-4000-8000-000000000001")

    @patch.object(Instance, "inst_xml", new_callable=PropertyMock)
    def test_acknowledgement_is_scoped_and_reversible(self, xml):
        xml.return_value = "<domain><devices><disk device='disk'><target dev='sda' bus='ide'/></disk></devices></domain>"
        url = reverse("tuning_review", args=[self.vm.pk])
        sig = self.client.get(url).context["visible"][0][-1]
        data = {"action": "ack", "signature": sig}
        self.assertEqual(len(self.client.post(url, data).context["muted"]), 1)
        self.assertEqual(len(self.client.get(url).context["visible"]), 1)
        self.assertFalse(self.client.post(url, {**data, "action": "restore"}).context["muted"])
        self.client.post(url, data)
        xml.return_value = xml.return_value.replace("ide", "sata")
        self.assertFalse(self.client.get(url).context["muted"])
        self.assertEqual(self.client.post(url, data).status_code, 409)

    def test_template_library_and_placement(self):
        self.vm.is_template = True
        self.vm.save()
        library = self.client.get(reverse("instances:flavors"), {"tab": "templates"})
        self.assertContains(library, reverse("instances:instance", args=[self.vm.pk]) + "#clone")
        values = {"hosts": [self.host.pk], "datacenter": "North", "customer": "Team", "cluster": "Lab"}
        self.assertRedirects(self.client.post(reverse("placement"), values), reverse("placement"))
        self.assertContains(self.client.get(reverse("inventory")), "North / Team / Lab")

    def test_manage_cluster_membership(self):
        from computes.models import Cluster
        url = reverse("placement")
        data = {"datacenter": "East", "customer": "Test", "cluster": "Web"}
        self.assertRedirects(self.client.post(url, dict(data, new_cluster="")), url)
        cluster = Cluster.objects.get(name="Web")
        self.assertContains(self.client.get(url), "East / Test / Web")
        self.assertContains(self.client.post(url, dict(data, new_cluster="")), "This cluster already exists.")
        manage = f"{url}?manage={cluster.pk}"
        data["revision"] = self.client.get(manage).context["revision"]
        self.assertRedirects(self.client.post(manage, dict(data, hosts=[self.host.pk])), url)
        self.assertEqual(self.client.post(manage, data).status_code, 409)
        data["revision"] = self.client.get(manage).context["revision"]
        self.host.refresh_from_db()
        self.assertTrue(cluster.contains(self.host))
        self.assertRedirects(self.client.post(manage, dict(data, cluster="Backend", hosts=[self.host.pk])), url)
        self.host.refresh_from_db()
        self.assertEqual(self.host.cluster, "Backend")
        data["revision"] = self.client.get(manage).context["revision"]
        self.assertRedirects(self.client.post(manage, dict(data, cluster="Backend")), url)
        self.host.refresh_from_db()
        self.assertEqual(self.host.cluster, "")
        self.assertEqual(self.vm.compute_id, self.host.pk)
        self.client.force_login(get_user_model().objects.create_user("viewer"))
        self.assertEqual(self.client.post(manage, data).status_code, 403)

    def test_physical_and_logical_inventory(self):
        from computes.inventory import detail
        from django.test import RequestFactory

        request = RequestFactory().get("/")
        request.user = self.user
        standalone = Compute.objects.create(name="solo", hostname="192.0.2.3", type=4)
        physical = detail(request, self.host)["branches"][0]["children"]
        self.assertEqual([(n["kind"], n["name"]) for n in physical], [("cluster", "lab"), ("host", "solo")])
        self.assertEqual(physical[0]["children"][0]["name"], "source")
        self.assertFalse(physical[0]["children"][0]["vms"])
        logical = detail(request, self.host, self.vm)["branches"][0]["children"]
        self.assertEqual(logical[0]["vms"], [self.vm])
        self.assertEqual(logical[1]["pk"], standalone.pk)
        self.assertFalse(standalone.shares_cluster(self.host))

    def test_logical_group_scope_and_resources(self):
        url = reverse("vm_group", args=[self.vm.pk])
        self.assertEqual(self.client.post(url, {"vm_group": "Web & API"}).status_code, 302)
        Instance.objects.create(compute=self.host, name="db", uuid="00000000-0000-4000-8000-000000000002")
        scope = {"site": "Default", "customer": "", "cluster": "lab", "group": "Web & API"}

        def sample(rows, hosts, **kwargs):
            for row in rows:
                row.info = [1, 0, 2048, 2, 0]

        with patch("instances.views.refresh_instance_database"), patch("instances.views.utils.vm_states", return_value={}), \
                patch("instances.views.utils.read_list_rows", side_effect=sample):
            response = self.client.get(reverse("instances:index"), scope)
            self.assertEqual(response.context["instances"], [self.vm])
            self.assertEqual(response.context["fleet"]["running_cpus"], 2)
            self.assertEqual(response.context["fleet"]["running_memory"], 2048 * 1024)
            self.assertIn("group=Web+%26+API", response.context["states_url"])
            poll = self.client.get(reverse("instances:states"), dict(scope, fleet=1))
            self.assertEqual(poll.status_code, 200)
            self.assertIn("<strong>1</strong>", poll.json()["fleet"])
        self.assertEqual(self.client.post(url, {"vm_group": ""}).status_code, 302)
        self.vm.refresh_from_db()
        self.assertEqual(self.vm.vm_group, "")
        self.client.force_login(get_user_model().objects.create_user("plain-user"))
        self.assertEqual(self.client.post(url, {"vm_group": "admin"}).status_code, 403)

    def test_rename_keeps_cluster_and_host_placement_together(self):
        from computes.models import Cluster, Datacenter
        url = reverse("placement")
        data = {"hosts": [self.host.pk], "datacenter": "East", "customer": "Tech", "cluster": "lab"}
        self.client.post(url, data)
        Datacenter.objects.create(name="West")
        site = url + "?site=East"
        self.assertContains(self.client.post(site, {"rename": "", "name": "West"}), "already in use")
        self.assertRedirects(self.client.post(site, {"rename": "", "name": "North"}), url)
        org = url + "?site=North&customer=Tech"
        self.assertRedirects(self.client.post(org, {"rename": "", "name": "IT"}), url)
        self.host.refresh_from_db()
        self.assertEqual(self.host.placement, "North / IT / lab")
        self.assertTrue(Cluster.objects.get(name="lab").contains(self.host))

    def test_create_an_empty_organization(self):
        url = reverse("placement")
        self.assertRedirects(self.client.post(url, {"datacenter": "East", "customer": "Acme", "new_org": ""}), url)
        self.assertContains(self.client.get(url), "site=East&amp;customer=Acme")
        self.host.refresh_from_db()
        self.assertEqual(self.host.customer, "")

    def test_language_preference_and_reset(self):
        url = reverse("accounts:profile") + "?page=language"
        self.client.post(reverse("appsettings"), {"PANEL_LANGUAGE": "sv"})
        self.assertContains(self.client.get(url), 'lang="sv" data-panel-theme')
        self.client.post(url, {"personal_language": "de"})
        self.assertContains(self.client.get(url), 'lang="de" data-panel-theme')
        self.client.post(url, {"personal_language": ""})
        self.assertContains(self.client.get(url), 'lang="sv" data-panel-theme')

    def test_windows_findings_and_sustained_pressure(self):
        from instances.tuning import findings, pressure

        xml = """<domain><description>Windows Domain Server 2022</description>
        <on_crash>destroy</on_crash><devices><video><model type="cirrus"/></video>
        <channel><target name="org.qemu.guest_agent.0"/></channel></devices></domain>"""
        self.assertEqual([row[0] for row in findings(xml)], ["Windows", "Video", "on_crash"])
        now = int(timezone.now().timestamp())
        samples = [[now - 900 + 300*i, 290_000_000_000*i, 1, 5] for i in range(4)]
        self.assertEqual([row[0] for row in pressure(samples)], ["CPU", "RAM"])
        samples[-1][1] = 0
        self.assertFalse(list(pressure(samples)))

    @patch.object(Instance, "inst_xml", new_callable=PropertyMock)
    def test_resource_tabs(self, xml):
        from instances.models import HostSample
        HostSample.objects.create(compute=self.host, online=True, cpu=72, memory=0)
        url = reverse("tuning")
        self.assertContains(self.client.get(url, {"tab": "hosts"}), "72%")
        review = reverse("tuning_review", args=[self.vm.pk])
        self.assertContains(self.client.get(url, {"tab": "resources"}), review + "?tab=resources")
        self.assertEqual(self.client.get(review, {"tab": "resources"}).status_code, 200)
        now = int(timezone.now().timestamp())
        self.vm.tuning_samples = [[now - 900 + 300*i, 290_000_000_000*i, 1, 5] for i in range(4)]
        self.vm.save(update_fields=["tuning_samples"])
        result = self.client.get(review, {"tab": "resources"})
        self.assertEqual([row[0] for row in result.context["visible"]], ["CPU", "RAM"])
        xml.assert_not_called()
        xml.return_value = "<domain><devices/></domain>"
        self.assertFalse(any(row[0] in ("CPU", "RAM") and row[2] == "graphics"
                             for row in self.client.get(review).context["visible"]))

    def test_roles(self):
        base = VMRole.objects.create(name="base", is_power=True)
        self.client.post(reverse("vm_roles"), {"name": "child", "parent": base.pk, "is_console": "on"})
        flags = VMRole.objects.get(name="child").effective()
        self.assertEqual({key for key, val in flags.items() if val}, {"is_console", "is_power"})

    def test_coverage_requires_an_intact_chain(self):
        target = BackupTarget.objects.create(name="test")
        args = dict(instance=self.vm, vm_name=self.vm.name, target=target, state=Backup.READY, verified_at=timezone.now())
        parent = Backup.objects.create(**args)
        Backup.objects.create(**args, parent=parent)
        self.assertEqual(protection()["verified"], 1)
        parent.damage = ["disk"]
        parent.save()
        self.assertEqual(protection()["missing"], 1)

    def test_balance_and_inventory(self):
        other = Compute.objects.create(cluster="lab", name="dest", hostname="192.0.2.2", type=4)
        HostSample.objects.create(compute=self.host, online=True, cpu=90, memory=10)
        HostSample.objects.create(compute=other, online=True, cpu=15, memory=10)
        self.assertContains(self.client.get(reverse("index")), "#migrate")
        other.maintenance_since = timezone.now()
        other.save()
        self.assertNotContains(self.client.get(reverse("index")), "#migrate")
        self.assertContains(self.client.get(reverse("inventory")), "example")
        self.client.force_login(get_user_model().objects.create_user("plain"))
        self.assertNotContains(self.client.get(reverse("inventory")), "example")
        self.assertEqual(self.client.get(reverse("tuning_review", args=[self.vm.pk])).status_code, 403)
