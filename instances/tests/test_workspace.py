from unittest.mock import Mock, patch, PropertyMock

from lxml import html

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import UserInstance
from accounts.rights import vm_rights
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

    def test_restart_console_respects_rights_without_polling_libvirt(self):
        from operations import claims
        from operations.models import Claim, Operation

        job = Operation.objects.create(kind="instance.restart", state=Operation.RUNNING,
                                       resource=claims.instance_key(self.vm.uuid), params={"instance": self.vm.pk})
        Claim.objects.create(operation=job, resource=job.resource, mode=Claim.EXCLUSIVE)
        url = reverse("instances:instance", args=[self.vm.pk])
        console = reverse("console", args=[self.host.pk, self.vm.uuid])
        with patch.object(Compute, "status", PropertyMock(return_value=False)), patch.object(Instance, "proxy", PropertyMock(side_effect=AssertionError)):
            for query in ({}, {"fragment": "job-status"}):
                page = self.client.get(url, query)
                self.assertContains(page, f'href="{console}"')
                self.assertContains(page, "10 minutes")
                self.assertNotContains(page, 'id="vm-workspace"')
            viewer = get_user_model().objects.create_user("viewer")
            viewer.userinstance_set.create(instance=self.vm, is_console=False)
            self.client.force_login(viewer)
            self.assertNotContains(self.client.get(url), 'data-window="console-')
            self.assertNotContains(self.client.get(url, {"fragment": "job-status"}), console)

    def test_migration_locks_workspace_and_power(self):
        from operations import claims
        from operations.models import Claim, Operation

        job = Operation.objects.create(kind="instance.migrate", state=Operation.RUNNING,
                                       resource=claims.instance_key(self.vm.uuid), params={"instance": self.vm.pk})
        Claim.objects.create(operation=job, resource=job.resource, mode=Claim.EXCLUSIVE)
        url = reverse("instances:instance", args=[self.vm.pk])
        with patch.object(Compute, "status", PropertyMock(side_effect=AssertionError)), \
                patch.object(Instance, "proxy", PropertyMock(side_effect=AssertionError)):
            page = self.client.get(url)
            self.assertContains(page, "Migration in progress")
            self.assertContains(page, "bi-arrow-left-right")
            self.assertNotContains(page, 'id="vm-summary"')
            self.assertContains(self.client.get(url, {"fragment": "job-status"}), "Migration in progress")
            response = self.client.post(reverse("instances:poweroff", args=[self.vm.pk]))
            self.assertEqual(response.status_code, 302)
            from instances.jobs import MigrateInstance, CreateSnapshot

            with self.assertRaises(claims.Busy):
                MigrateInstance().validate(self.user, {"instance": self.vm.pk, "target": 999})
            with self.assertRaises(claims.Busy):
                CreateSnapshot().validate(self.user, {"instance": self.vm.pk, "name": "snap", "external": True})
            viewer = get_user_model().objects.create_user("viewer")
            self.client.force_login(viewer)
            self.assertEqual(self.client.get(url).status_code, 404)
            viewer.userinstance_set.create(instance=self.vm)
            private = self.client.get(url)
            self.assertContains(private, "Migration in progress")
            self.assertNotContains(private, str(job.pk))

            job.phase = "Private progress"
            job.save(update_fields=["phase"])
            poll = {"fragment": "job-status"}
            fragment = self.client.get(url, poll)
            self.assertNotContains(fragment, "Private progress")
            self.assertNotContains(fragment, str(job.pk))
            viewer.userinstance_set.all().delete()
            self.assertEqual(self.client.get(url, poll).status_code, 404)
            self.client.force_login(self.user)
            job.phase = "<b>Copying</b>"
            job.save(update_fields=["phase"])
            fragment = self.client.get(url, poll)
            self.assertContains(fragment, "&lt;b&gt;Copying&lt;/b&gt;")
            self.assertNotContains(fragment, "<b>Copying</b>")

    def test_backup_navigation(self):
        from operations import claims
        from operations.models import Claim, Operation

        from instances.models import SavedConfig, VMSample

        SavedConfig.note(self.vm, "<domain><memory>2097152</memory><vcpu>4</vcpu><description>private</description></domain>")
        job = Operation.objects.create(kind="backup.create", state=Operation.RUNNING,
                                       resource=claims.instance_key(self.vm.uuid), params={"instance": self.vm.pk},
                                       phase="Copying", progress_done=123, progress_total=456)
        Claim.objects.create(operation=job, resource=job.resource, mode=Claim.EXCLUSIVE)
        url = reverse("instances:instance", args=[self.vm.pk])
        with patch.object(Compute, "status", PropertyMock(side_effect=AssertionError)), \
                patch.object(Instance, "proxy", PropertyMock(side_effect=AssertionError)):
            page = self.client.get(url)
            self.assertContains(page, "Copying")
            self.assertContains(page, "2048 MiB")
            self.assertContains(page, "4 vCPU")
            self.assertNotContains(page, "<description>")
            self.assertIsNone(page.context["last"])  # it was off
            VMSample.objects.create(instance=self.vm, at=timezone.now(), cpu=12, memory=40, disk_io=3)
            running = self.client.get(url)
            self.assertContains(running, "12%")
            self.assertContains(running, f'data-url="{reverse("console", args=[self.host.pk, self.vm.uuid])}"')
            self.assertContains(running, 'data-bs-target="#backups-dialog"')
            self.assertContains(running, " disabled><i", count=2)  # power, settings
            self.assertNotContains(page, "instance_status.js")
            self.assertEqual(self.client.get(url, {"fragment": "snapshots"}).status_code, 409)
            check = self.client.get(url, {"fragment": "backup-check"})
            self.assertEqual(check.json()["problem"], "Backup in progress")
            from instances.monitoring import sample_guests

            domain = Mock()
            domain.snapshotNum.return_value = 0
            domain.UUIDString.return_value = self.vm.uuid
            connection = Mock()
            connection.getAllDomainStats.return_value = [(domain, {})]
            with patch.object(Compute, "connection", PropertyMock(return_value=connection)):
                sample_guests(self.host)
            domain.XMLDesc.assert_not_called()
            self.assertEqual(self.client.get(reverse("instances:nic_addresses", args=[self.vm.pk])).json(), {})
            self.assertContains(page, "bi-archive-fill", count=2)
            self.assertContains(page, reverse("operations:job", args=[job.pk]))
            with patch("instances.views.utils.vm_states", return_value={}):
                states = self.client.get(reverse("instances:states"), {"inventory": 1})
                self.assertEqual(states.json()["activities"][self.vm.uuid]["icon"], "archive-fill")
                self.assertEqual(states.json()["activities"][self.vm.uuid]["percent"], 26)
            job.progress_done = 222
            job.save()
            poll = {"fragment": "job-status"}
            self.assertContains(self.client.get(url, poll), 'value="48"')
            job.state = Operation.SUCCEEDED
            job.save()
            self.assertEqual(self.client.get(url, poll).status_code, 204)

    @patch("instances.views.quick.get_instance", new_callable=Mock)
    def test_inventory_quick_snapshot(self, lookup):
        url = reverse("instances:quick_action", args=[self.vm.pk, "snapshots"])
        vm = lookup.return_value
        vm.pk, vm.status, vm.guest_agent_ready = self.vm.pk, 1, True
        vm.held_by_job = vm.newer_than_current_snapshot = False
        vm.snapshot_warning = ""
        vm.snapshot_jobs = vm.internal_snapshots = []
        response = self.client.get(url)
        self.assertContains(response, reverse("instances:create_external_snapshot", args=[vm.pk]))
        self.assertContains(response, 'name="quiesce" checked')
        self.assertContains(response, 'name="memory"')
        self.assertContains(response, 'data-advanced')
        self.assertContains(response, 'name="submission_key"')
        vm.snapshot_warning = "Disk vda is not a file"
        blocked = self.client.get(url)
        self.assertContains(blocked, vm.snapshot_warning)
        self.assertNotContains(blocked, "<form")
        vm.snapshot_warning = ""
        vm.internal_snapshots = ["existing"]
        self.assertNotContains(self.client.get(url), "<form")
        vm.held_by_job = True
        self.assertContains(self.client.get(url), "Wait for the current VM job")
        self.assertEqual(self.client.post(url).status_code, 405)

    @patch("instances.views.quick.migration_target")
    @patch("instances.views.quick.get_instance", new_callable=Mock)
    def test_inventory_quick_migration(self, lookup, check):
        from libvirt import libvirtError

        url = reverse("instances:quick_action", args=[self.vm.pk, "migrate"])
        target = Compute.objects.create(name="peer", hostname="192.0.2.2", cluster="lab", type=4)
        vm = lookup.return_value
        vm.pk, vm.compute, vm.compute_id = self.vm.pk, self.host, self.host.pk
        vm.held_by_job, vm.status, vm.snapshots = False, 1, []
        vm.proxy.get_hostdevs.return_value = ([], [], [])
        response = self.client.get(url)
        check.assert_called_once_with(vm, target.pk)
        self.assertContains(response, f'value="{target.pk}" data-peer')
        self.assertContains(response, reverse("instances:migrate_plan", args=[vm.pk]))
        self.assertContains(response, 'type="submit" disabled')
        self.assertContains(response, 'name="compress"')
        self.assertContains(response, 'name="delete_source"')
        self.assertContains(response, 'data-advanced')
        check.side_effect = libvirtError("offline")
        self.assertNotContains(self.client.get(url), "<form")
        vm.snapshots = ["existing"]
        self.assertContains(self.client.get(url), "A VM with snapshots cannot be migrated")

    def test_cluster_dialogs_isolate_changes(self):
        from computes.models import Cluster

        cluster = Cluster.objects.get(name="lab")
        url = reverse("placement") + f"?manage={cluster.pk}&dialog="
        edit = self.client.get(url + "edit")
        self.assertNotContains(edit, 'name="hosts"')
        self.assertContains(edit, 'name="placement_rule"')
        doc = html.fromstring(edit.content)
        (form,) = doc.xpath("//form[@id='cluster-editor']")
        self.assertEqual([e.get("name") for e in form.xpath(".//label//select|.//label//input")], ["customer", "datacenter", "cluster"])
        self.assertEqual(form.xpath(".//select[@name='customer']/option/text()")[0], "Default")
        self.assertEqual(form.xpath(".//select[@name='datacenter']/option[@selected]/@value"), ["Default"])
        self.assertFalse(form.xpath(".//a[contains(., 'Infrastructure')]"))
        result = self.client.post(url + "edit", dict(revision=edit.context["revision"], datacenter="Default",
                                                       customer="", cluster="Renamed", placement_rule="manual"))
        self.assertEqual(result.status_code, 302)
        self.host.refresh_from_db()
        self.assertEqual(self.host.cluster, "Renamed")
        members = self.client.get(url + "members")
        self.assertNotContains(members, 'name="placement_rule"')
        self.assertNotContains(members, 'name="datacenter"')
        self.assertContains(members, 'name="hosts"')
        result = self.client.post(url + "members", dict(revision=members.context["revision"], cluster="Ignored"))
        self.assertEqual(result.status_code, 302)
        cluster.refresh_from_db()
        self.host.refresh_from_db()
        self.assertEqual((cluster.name, cluster.placement_rule), ("Renamed", "manual"))
        self.assertFalse(cluster.contains(self.host))

    def test_cluster_presets_are_independent(self):
        from computes.models import Cluster
        from instances.models import Flavor

        cluster = Cluster.objects.get(name="lab")
        for group in (cluster, Cluster.default()):
            Flavor.objects.create(cluster=group, label="custom", memory=512, disk=10, vcpu=2)
        page = self.client.get(reverse("instances:flavors") + "?site=Default&cluster=lab")
        self.assertEqual(list(page.context["flavors"]), [Flavor.objects.get(cluster=cluster, label="custom")])

    def test_cluster_placement_rule(self):
        from computes.models import Cluster

        cluster = Cluster.objects.get(name="lab")
        url = reverse("placement") + f"?manage={cluster.pk}"
        self.assertEqual(self.client.post(url, {"placement_rule": "invalid"}).status_code, 400)
        self.assertEqual(self.client.post(url, {"placement_rule": "memory"}).status_code, 302)
        cluster.refresh_from_db()
        self.assertEqual(cluster.placement_rule, "memory")

        def read(hosts):
            for host in hosts:
                host.status = True
                host.shown_capacity = {"memory": 8192, "cpus": 4, "assigned": {"running": 1024}, "vcpus": {"running": 2}}

        with patch("computes.views.read_hosts", read), patch.object(Compute, "ram_usage", 20), \
                patch.object(Compute, "cpu_count", 4), patch.object(Compute, "ram_size", 8192):
            response = self.client.get(reverse("instances:index"), {
                "new": "1", "site": cluster.datacenter, "customer": cluster.customer, "cluster": cluster.name})
        self.assertEqual(response.context["preferred"], self.host.pk)
        self.assertContains(response, "Recommended")

    def test_maintenance_successes_are_quiet_and_failures_stay_visible(self):
        from operations.models import Operation

        for state in (Operation.SUCCEEDED, Operation.FAILED):
            Operation.objects.create(kind="panel.maintenance", username="system", submission_key=state,
                                     resource_label="Cleanup", state=state, finished_at=timezone.now())
        response = self.client.get(reverse("activity"))
        self.assertNotContains(response, 'data-notice="maintenance-')
        self.assertContains(response, 'data-notice="job-', count=1)
        self.assertNotContains(response, "data-maintenance")

    def test_shared_vm_notices_do_not_grant_job_access(self):
        from accounts.models import UserInstance
        from operations.models import Operation

        viewer = get_user_model().objects.create_user("viewer")
        for state in (Operation.SUCCEEDED, Operation.FAILED):
            Operation.objects.create(kind="panel.change", username=self.user.username, user=self.user,
                                     submission_key=state, resource=f"instance:{self.vm.uuid}", state=state,
                                     resource_label="private-label", finished_at=timezone.now())
        url = reverse("activity")
        self.assertContains(self.client.get(url), "private-label")
        self.client.force_login(viewer)
        self.assertNotContains(self.client.get(url), 'data-notice="job-')
        UserInstance.objects.create(user=viewer, instance=self.vm)
        response = self.client.get(url)
        self.assertContains(response, 'data-notice="job-', count=2)
        self.assertContains(response, self.vm.name)
        self.assertNotContains(response, "private-label")
        self.assertNotContains(response, self.user.username)
        self.assertFalse(Operation.visible_to(viewer).exists())

    def test_palette_visibility(self):
        url = reverse("inventory") + "?palette=1"
        response = self.client.get(url)
        self.assertContains(response, self.vm.uuid)
        self.assertContains(response, reverse("overview", args=[self.host.pk]))
        def may():
            link, = html.fromstring(self.client.get(url).content).xpath("//a[@data-vm]")
            return set(link.get("data-may").split())
        self.assertLessEqual({"admin", "power", "console"}, may())
        # what the search offers to do with a VM is what the user may do
        viewer = get_user_model().objects.create_user("sees")
        UserInstance.objects.create(user=viewer, instance=self.vm)
        self.client.force_login(viewer)
        self.assertNotIn("admin", may())
        self.assertEqual(may(), set(vm_rights(viewer, self.vm)))
        self.client.force_login(get_user_model().objects.create_user("restricted"))
        response = self.client.get(url)
        self.assertNotContains(response, self.vm.uuid)
        self.assertNotContains(response, self.host.hostname)
        self.assertNotContains(response, reverse("placement"))

    @patch.object(Instance, "inst_xml", new_callable=PropertyMock)
    def test_acknowledgement_is_scoped_and_reversible(self, xml):
        xml.return_value = "<domain><devices><disk device='disk'><target dev='sda' bus='ide'/></disk></devices></domain>"
        url = reverse("tuning_review", args=[self.vm.pk])
        sig = self.client.get(url).context["visible"][0].signature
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
        self.assertNotContains(self.client.get(reverse("instances:flavors"), {"tab": "templates"}), reverse("instances:instance", args=[self.vm.pk]) + "#clone")
        library = self.client.get(reverse("instances:flavors"), {"tab": "templates", "cluster": "lab"})
        self.assertContains(library, reverse("instances:instance", args=[self.vm.pk]) + "#clone")
        values = {"hosts": [self.host.pk], "datacenter": "North", "customer": "Team", "cluster": "Lab"}
        self.assertRedirects(self.client.post(reverse("placement"), values), reverse("placement"))
        self.assertContains(self.client.get(reverse("inventory")), "Team / North / Lab")

    def test_manage_cluster_membership(self):
        from computes.models import Cluster
        url = reverse("placement")
        data = {"datacenter": "East", "customer": "Test", "cluster": "Web"}
        self.assertRedirects(self.client.post(url, dict(data, new_cluster="")), url)
        cluster = Cluster.objects.get(name="Web")
        self.assertContains(self.client.get(url), "Test / East / Web")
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
        self.assertEqual(self.host.placement, "Default / Default / Default")
        self.assertEqual(self.vm.compute_id, self.host.pk)
        self.client.force_login(get_user_model().objects.create_user("viewer"))
        self.assertEqual(self.client.post(manage, data).status_code, 403)

    def test_empty_group_and_cluster_totals(self):
        from computes.models import Cluster
        from computes.inventory import cluster_totals
        cluster = Cluster.objects.get(name="lab")
        Cluster.objects.create(datacenter="Default", name="Empty")
        url = reverse("placement") + f"?manage={cluster.pk}&group=1"
        self.assertContains(self.client.get(url), "VM group")
        self.assertEqual(self.client.post(url, {"name": "Web"}).status_code, 302)
        self.assertContains(self.client.get(reverse("placement")), "group=Web")
        self.vm.info = [1]
        rows = cluster_totals({}, [self.host], [self.vm], {self.host.pk: (1024, 2)}, {self.host.pk: (2048, 4)})
        self.assertEqual(rows[0]["hosts"], 0)
        self.assertEqual(rows[-1]["memory"], 1048576)
        self.assertEqual(rows[-1]["running"], 1)

    def test_unified_inventory(self):
        from computes.inventory import detail
        from django.test import RequestFactory

        request = RequestFactory().get("/")
        request.user = self.user
        standalone = Compute.objects.create(name="solo", hostname="192.0.2.3", type=4)
        org = detail(request, self.host)["branches"][0]
        self.assertEqual((org["kind"], org["name"]), ("organization", "Default"))
        site = org["children"][0]
        self.assertEqual((site["kind"], site["name"]), ("site", "Default"))
        physical = site["children"]
        self.assertEqual([(n["kind"], n["name"]) for n in physical], [("cluster", "Default"), ("cluster", "lab")])
        servers, logical = physical[1]["children"]
        self.assertEqual((servers["kind"], logical["kind"]), ("physical", "logical"))
        self.assertEqual(servers["children"][0]["name"], "source")
        self.assertFalse(servers["vms"])
        self.assertEqual(logical["vms"], [self.vm])
        self.assertEqual(physical[0]["children"][0]["children"][0]["pk"], standalone.pk)
        self.assertFalse(standalone.shares_cluster(self.host))
        other = Compute.objects.create(name="solo2", hostname="192.0.2.4", type=4)
        self.assertTrue(standalone.shares_cluster(other))

    def test_default_migration_preserves_custom_placements(self):
        from importlib import import_module
        from types import SimpleNamespace
        from django.apps import apps
        from django.db import connection
        from computes.models import Cluster

        hosts = [Compute.objects.create(name=name, hostname=f"192.0.2.{i}", cluster=name, type=4)
                 for i, name in enumerate(("legacy", "shared", "policy", "folders", "assigned"), 10)]
        Compute.objects.create(name="peer", hostname="192.0.2.20", cluster="shared", type=4)
        Cluster.objects.filter(name="policy").update(placement_rule="manual")
        Cluster.objects.filter(name="folders").update(vm_groups=["Empty"])
        Instance.objects.create(compute=hosts[-1], name="grouped", uuid="grouped", vm_group="Apps")
        migration = import_module("computes.migrations.0022_default_inventory")
        migration.populate(apps, SimpleNamespace(connection=connection))
        for host in hosts:
            host.refresh_from_db()
            self.assertEqual(host.cluster, "Default" if host.name == "legacy" else host.name)
        self.assertFalse(Cluster.objects.filter(name="legacy").exists())

    def test_same_site_name_is_scoped_to_its_organization(self):
        from computes.inventory import scoped
        from django.test import RequestFactory

        url = reverse("placement")
        for org in ("A", "B"):
            self.client.post(url + "?create=organization", {"name": org})
            self.client.post(url + "?create=site&customer=" + org, {"name": "North"})
            self.assertEqual(self.client.post(url + "?create=cluster&site=North&customer=" + org,
                                              {"name": "Web"}).status_code, 302)
        hosts = [Compute.objects.create(name=org, hostname=org, datacenter="North",
                                        customer=org, cluster="Web", type=4) for org in ("A", "B")]
        request = RequestFactory().get("/", {"customer": "B"})
        request.user = self.user
        self.assertEqual(scoped(request, hosts), [hosts[1]])

    def test_inventory_capacity_by_site_and_cluster(self):
        from computes.models import Cluster, Organization

        Organization.objects.create(name="Acme", site="Empty")
        Cluster.objects.create(customer="Acme", datacenter="West", name="Spare")
        for org, cluster, cpu in [("Acme", "Web", 2), ("Acme", "Data", 6), ("Other", "Web", 8)]:
            host = Compute.objects.create(name=org + cluster, hostname=org + cluster, type=4,
                                          customer=org, datacenter="West", cluster=cluster)
            HostSample.objects.create(compute=host, online=True, cpu=cpu * 10, memory=50)

        def read(hosts):
            for host in hosts:
                cpus = 2 if host.cluster == "Web" else 6
                host.shown_capacity = {"cpus": cpus, "memory": 1024, "vcpus": {"all": 2},
                                       "assigned": {"all": 512}, "vm_count": 3, "vms": {"running": 1}}

        with patch("computes.views.read_hosts", side_effect=read):
            url = reverse("computes")
            root = self.client.get(url, {"inventory": 1})
            self.assertIn("Acme", [r["name"] for r in root.context["summaries"]])
            org = self.client.get(url, {"customer": "Acme"})
            empty, west = org.context["summaries"]
            self.assertEqual((empty["name"], empty["hosts"]), ("Empty", 0))
            self.assertEqual((west["name"], west["hosts"], west["vms"], west["running"]), ("West", 2, 6, 2))
            self.assertEqual(west["cpu"], {"assigned": 4, "total": 8, "usage": 50})
            self.assertEqual(west["memory"]["total"], 2048)
            self.assertContains(org, "50% in use")
            site = self.client.get(url, {"customer": "Acme", "site": "West"})
            self.assertEqual([(r["name"], r["hosts"]) for r in site.context["summaries"]],
                             [("Data", 1), ("Spare", 0), ("Web", 1)])
            self.assertNotContains(site, 'data-meter=')

    def test_create_hierarchy_from_context_menu(self):
        from computes.models import Cluster

        url = reverse("placement")
        for query, name in [("organization", "Acme"), ("site&customer=Acme", "West"),
                            ("cluster&customer=Acme&site=West", "Web")]:
            path = url + "?create=" + query
            self.assertContains(self.client.get(path), 'name="name"')
            self.assertEqual(self.client.post(path, {"name": name}).status_code, 302)
            self.assertContains(self.client.post(path, {"name": name}), "already in use")
        self.assertTrue(Cluster.objects.filter(datacenter="West", customer="Acme", name="Web").exists())
        response = self.client.get(url)
        self.assertNotContains(response, "tree-add")
        detail = reverse("instances:instance", args=[self.vm.pk])
        console = reverse("console", args=[self.host.pk, self.vm.uuid])
        self.assertContains(response, f'href="{console}" data-window="console-{self.vm.uuid}"')
        for label in ("Open console", "Create snapshot", "Migrate to new host", "Edit settings", "Move to group"):
            self.assertContains(response, label)
        for tab in ("access", "resize", "graphics", "backups"):
            self.assertNotContains(response, f'href="{detail}#{tab}"')
        for tab in ("snapshots", "settings", "migrate"):
            self.assertContains(response, f'href="{detail}#{tab}"')
        self.assertContains(response, "Create organization")
        self.assertContains(response, "Add virtual machine")
        self.assertEqual(self.client.get(url + "?create=cluster&customer=Acme&site=Fake").status_code, 404)

    def test_cluster_media_and_backups(self):
        scope = {"customer": "", "site": "Default", "cluster": "lab"}
        other = Compute.objects.create(name="outside", hostname="192.0.2.3", type=4, iso_pool="outside-media")
        vm = Instance.objects.create(compute=other, name="outside-vm", uuid="00000000-0000-4000-8000-000000000002")
        target = BackupTarget.objects.create(name="test")
        for item in (self.vm, vm):
            Backup.objects.create(instance=item, vm_name=item.name, target=target, state=Backup.READY)
        media = self.client.get(reverse("storage_pools"), dict(scope, media=1))
        self.assertContains(media, reverse("storage", args=[self.host.pk, "iso"]))
        self.assertNotContains(media, "outside-media")
        page = self.client.get(reverse("vmbackups:index"), dict(scope, state=Backup.READY))
        self.assertEqual([row.instance for row in page.context["rows"]], [self.vm])
        self.assertEqual([row.vm for row in self.client.get(reverse("vmbackups:index"), scope).context["coverage"]], [self.vm])
        self.assertContains(page, 'aria-label="Cluster"')
        self.assertNotContains(page, 'name="scope"')
        self.assertContains(page, 'name="cluster" value="lab"')
        self.assertEqual(self.client.get(reverse("vmbackups:index")).context["covered"], 2)

    @patch("networks.views._host_networks")
    def test_cluster_network_matrix(self, report):
        for number, name in enumerate(("dest", "offline", "empty"), 2):
            Compute.objects.create(cluster="lab", name=name, hostname=f"192.0.2.{number}", type=4)
        Compute.objects.create(name="outside", hostname="192.0.2.9", type=4)

        def inventory(host):
            if host.name == "offline":
                return None
            if host.name == "empty":
                return {}
            return {"lan": dict(status=host.name == "source", mode="bridge", profile={"device": host.name})}

        report.side_effect = inventory
        response = self.client.get(reverse("cluster_networks"), {"customer": "", "site": "Default", "cluster": "lab"})
        self.assertEqual(report.call_count, 4)
        for label in ("Inactive", "Missing", "Unknown", "Different settings", "1/4 active"):
            self.assertContains(response, label)
        self.assertNotIn(Compute.objects.get(name="outside"), response.context["hosts"])

    def test_storage_is_scoped_to_the_selected_cluster(self):
        other = Compute.objects.create(name="outside", hostname="192.0.2.3", type=4)
        response = self.client.get(reverse("storage_pools"), {"customer": "", "site": "Default", "cluster": "lab"})
        self.assertEqual(response.context["hosts"], [self.host])
        self.assertNotIn(other, response.context["hosts"])
        self.assertContains(response, f'data-check="?host={self.host.pk}"')
        self.assertNotContains(response, f'data-check="?host={other.pk}"')

    def test_nested_inventory_groups(self):
        from computes.models import Cluster

        cluster = Cluster.objects.get(name="lab")
        url = reverse("placement") + f"?manage={cluster.pk}&group=1"
        for parent, name in (("", "A"), ("A", "B"), ("A / B", "C")):
            from urllib.parse import urlencode
            page = self.client.post(url + "&" + urlencode({"parent": parent}), {"name": name})
            self.assertEqual(page.status_code, 302)
        page = self.client.get(reverse("placement"))
        self.assertContains(page, 'data-group="A / B / C"')
        move = dict(cluster_id=cluster.pk, previous_group="", vm_group="A / B / C")
        self.assertEqual(self.client.post(reverse("vm_group", args=[self.vm.pk]), move).status_code, 302)
        self.vm.refresh_from_db()
        self.assertEqual(self.vm.vm_group, "A / B / C")
        self.assertEqual(self.client.post(url + "&parent=unknown", {"name": "D"}).status_code, 404)

    def test_folder_changes(self):
        from computes.models import Cluster

        cluster = Cluster.objects.get(name="lab")
        cluster.vm_groups = ["Web", "Web / API", "Web / API / Edge"]
        cluster.save()
        self.vm.vm_group = cluster.vm_groups[-1]
        self.vm.save()
        url = reverse("placement") + f"?manage={cluster.pk}&old=Web&change="
        self.client.post(url + "remove")
        cluster.refresh_from_db()
        self.assertEqual(len(cluster.vm_groups), 3)
        self.client.post(url + "group", {"name": "Apps"})
        self.vm.refresh_from_db()
        self.assertEqual(self.vm.vm_group, "Apps / API / Edge")
        self.vm.vm_group = ""
        self.vm.save()
        self.client.post(url.replace("Web", "Apps") + "remove")
        cluster.refresh_from_db()
        self.assertEqual(cluster.vm_groups, [])

    def test_renamed_default_stays_default(self):
        from computes.models import Cluster, Datacenter, Organization
        from django.db import transaction
        from django.db.models.deletion import ProtectedError

        original = Cluster.default()
        url = reverse("placement")
        for query, name in [("organization&customer=", "Acme"), ("site&customer=Acme&site=Default", "North"),
                            (f"cluster&manage={original.pk}&old=Default", "Production")]:
            self.assertEqual(self.client.post(url + "?change=" + query, {"name": name}).status_code, 302)
        self.assertEqual(Cluster.default().pk, original.pk)
        host = Compute.objects.create(name="new", hostname="192.0.2.98", type=4)
        self.assertEqual(host.placement, "Acme / North / Production")
        self.assertFalse(Cluster.objects.filter(customer="").exists())
        self.assertNotIn("Default", Datacenter.names())
        for obj in [Cluster.default(), Organization.objects.get(site="North", name="Acme"), Datacenter.objects.get(name="North")]:
            with self.assertRaises(ProtectedError), transaction.atomic():
                obj.delete()

    def test_repair_recreated_default(self):
        from importlib import import_module
        from types import SimpleNamespace
        from django.apps import apps
        from django.db import connection
        from computes.models import Cluster
        from logs.models import Logs

        original = Cluster.default()
        Cluster.objects.filter(pk=original.pk).update(customer="Acme", is_default=None, vm_groups=["Web"])
        Logs.objects.create(user="admin", message="Organization Default: rename to Acme", success=True)
        copy = Cluster.objects.create(customer="", datacenter="Default", name="Default")
        migration = import_module("computes.migrations.0023_default_identity")
        migration.identify_default(apps, SimpleNamespace(connection=connection))
        self.assertFalse(Cluster.objects.filter(pk=copy.pk).exists())
        self.assertEqual(Cluster.default().pk, original.pk)
        self.assertEqual(Cluster.default().vm_groups, ["Web"])

    def test_move_default_and_remove_empty_branch(self):
        from computes.models import Cluster, Organization, Datacenter
        from operations.jobs import action_of
        from operations.models import Operation

        old = Cluster.default()
        cluster = Cluster.objects.get(name="lab")
        cluster.vm_groups = ["Web / Apps"]
        cluster.save()
        Organization.objects.create(name="Acme", site="West")
        Datacenter.objects.get_or_create(name=old.datacenter)
        base = reverse("placement")
        url = base + f"?manage={cluster.pk}&change="
        remove = base + "?change=delete_organization&customer="
        self.client.post(remove)
        self.assertTrue(Cluster.objects.filter(pk=cluster.pk).exists())
        self.client.post(url + "move_cluster", {"destination": "site=West&customer=Acme"})
        cluster.refresh_from_db()
        self.host.refresh_from_db()
        self.assertEqual(cluster.customer, "Acme")
        self.assertTrue(cluster.contains(self.host))
        self.assertEqual(cluster.vm_groups, ["Web / Apps"])
        self.client.post(remove)
        self.assertTrue(Cluster.objects.filter(pk=old.pk).exists())
        self.client.post(remove + "Acme")
        self.assertTrue(Cluster.objects.filter(pk=cluster.pk).exists())
        self.client.post(url + "default")
        self.assertEqual(Cluster.default(), cluster)
        self.client.post(url + "delete_cluster")
        self.assertEqual(Cluster.default(), cluster)
        self.client.post(remove)
        self.assertFalse(Cluster.objects.filter(pk=old.pk).exists())
        self.assertFalse(Datacenter.objects.filter(name=old.datacenter).exists())
        self.assertTrue(Instance.objects.filter(pk=self.vm.pk, compute=self.host).exists())
        self.client.post(url + "cluster&old=lab", {"name": "KVM Cluster 1"})
        job = Operation.objects.get(params__action="rename to KVM Cluster 1")
        self.assertEqual(action_of(job), "Rename cluster")
        self.assertContains(self.client.get(reverse("operations:job", args=[job.pk])), "rename to KVM Cluster 1")
        self.assertEqual(Cluster.default().name, "KVM Cluster 1")
        self.assertEqual(Cluster.objects.count(), 1)

    def test_inventory_rename(self):
        from computes.models import Cluster

        cluster = Cluster.objects.get(name="lab")
        url = reverse("placement")
        self.client.post(url + f"?change=cluster&manage={cluster.pk}&old=lab", {"name": "East"})
        self.client.post(url + "?change=organization&customer=", {"name": "Acme"})
        self.client.post(url + "?change=site&customer=Acme&site=Default", {"name": "North"})
        cluster.refresh_from_db()
        self.host.refresh_from_db()
        self.assertTrue(cluster.contains(self.host))
        self.assertEqual((cluster.customer, cluster.datacenter, cluster.name), ("Acme", "North", "East"))

    @patch("instances.jobs._domain")
    def test_rename_job(self, domain):
        from instances.jobs import RenameInstance
        from operations.models import Operation
        from unittest.mock import Mock
        from libvirt import libvirtError

        self.client.post(reverse("instances:rename_vm", args=[self.vm.pk]), {"name": "vm-new", "submission_key": "rename-test123"})
        op = Operation.objects.get(kind="instance.rename")
        job = RenameInstance()
        job.precheck(op, Mock())
        dom = domain.return_value
        dom.name.return_value = self.vm.name
        dom.isActive.return_value = True
        with self.assertRaises(libvirtError):
            job.run(op, Mock())
        dom.rename.assert_not_called()
        dom.isActive.return_value = dom.hasManagedSaveImage.return_value = False
        job.run(op, Mock())
        dom.rename.assert_called_once_with("vm-new", 0)
        self.vm.refresh_from_db()
        self.assertEqual(self.vm.name, "vm-new")

    def test_backup_schedule_scope(self):
        from computes.models import Cluster
        from vmbackups.models import BackupPolicy, BackupRun

        target = BackupTarget.objects.create(name="daily")
        policy = BackupPolicy.objects.create(name="night", time="02:00", keep=3, target=target, compute=self.host)
        BackupRun.objects.create(policy=policy, instance=self.vm, day=timezone.localdate(), state=BackupRun.FAILED)
        scope = Cluster.objects.get(name="lab").pk
        page = self.client.get(reverse("vmbackups:index"), {"scope": scope, "tab": "runs"})
        self.assertEqual(page.context["schedules"][0][-1], "failed")
        self.assertFalse(self.client.get(reverse("vmbackups:index"), {"scope": "org:other", "tab": "runs"}).context["schedules"])
        outside = Compute.objects.create(name="outside", hostname="192.0.2.3", type=4)
        form = self.client.get(reverse("vmbackups:target_new"), {"cluster_id": scope}).context["form"]
        self.assertNotIn(outside, form.fields["compute"].queryset)

    def test_drag_nested_group(self):
        from computes.models import Cluster

        cluster = Cluster.objects.get(name="lab")
        groups = ["Web", "Web / API", "Web / API / Edge", "Data", "Data / API", "Apps"]
        cluster.vm_groups = groups
        cluster.save()
        self.vm.vm_group = "Web / API / Edge"
        self.vm.save()
        url = reverse("placement") + f"?manage={cluster.pk}&change=move_group"
        data = dict(cluster_id=cluster.pk, previous_group="Web / API")
        for target in ("Web / API", "Web / API / Edge", "Data"):
            self.client.post(url, dict(data, vm_group=target))
            cluster.refresh_from_db()
            self.assertEqual(cluster.vm_groups, groups)
        self.assertEqual(self.client.post(url, dict(data, vm_group="Missing")).status_code, 404)
        self.assertEqual(self.client.post(url, dict(data, vm_group="Apps", cluster_id=0)).status_code, 404)
        for target, new in (("Apps", "Apps / API"), ("", "API")):
            response = self.client.post(url, dict(data, vm_group=target))
            self.assertEqual(response.status_code, 302)
            self.vm.refresh_from_db()
            cluster.refresh_from_db()
            self.assertEqual(self.vm.vm_group, new + " / Edge")
            self.assertEqual(self.vm.compute_id, self.host.pk)
            self.assertIn(new, cluster.vm_groups)
            self.assertIn(new + " / Edge", cluster.vm_groups)
            self.assertNotIn(data["previous_group"], cluster.vm_groups)
            data["previous_group"] = new

    def test_inventory_drag_group(self):
        from computes.models import Cluster

        cluster = Cluster.objects.get(name="lab")
        cluster.vm_groups = ["Web", "Data", "Platform / Services"]
        cluster.save()
        url = reverse("vm_group", args=[self.vm.pk])
        data = dict(cluster_id=cluster.pk, previous_group="", vm_group="Web", next=reverse("placement"))
        self.assertEqual(self.client.post(url, dict(data, cluster_id=0)).status_code, 404)
        self.assertEqual(self.client.post(url, dict(data, vm_group="Missing")).status_code, 404)
        self.assertRedirects(self.client.post(url, data), data["next"], fetch_redirect_response=False)
        self.assertEqual(self.client.post(url, data).status_code, 404)
        for old, new in (("Web", "Data"), ("Data", "Platform"), ("Platform", "Platform / Services"), ("Platform / Services", "")):
            response = self.client.post(url, dict(data, previous_group=old, vm_group=new))
            self.assertEqual(response.status_code, 302)
            self.vm.refresh_from_db()
            self.assertEqual((self.vm.vm_group, self.vm.compute_id), (new, self.host.pk))

    def test_assign_group_only_within_cluster(self):
        from computes.models import Cluster

        cluster = Cluster.objects.get(name="lab")
        cluster.vm_groups = ["Web"]
        cluster.save()
        url = reverse("placement") + f"?manage={cluster.pk}&assign=Web"
        other = Compute.objects.create(name="solo", hostname="192.0.2.3", type=4)
        outsider = Instance.objects.create(compute=other, uuid="other", name="other")
        self.assertContains(self.client.get(url), 'name="guests"')
        self.assertEqual(self.client.post(url, {"guests": [outsider.pk]}).status_code, 200)
        outsider.refresh_from_db()
        self.assertFalse(outsider.vm_group)
        self.assertEqual(self.client.post(url, {"guests": [self.vm.pk]}).status_code, 302)
        self.vm.refresh_from_db()
        self.assertEqual(self.vm.vm_group, "Web")

    def test_logical_group_scope_and_resources(self):
        url = reverse("vm_group", args=[self.vm.pk])
        self.assertEqual(self.client.post(url, {"vm_group": "Web & API"}).status_code, 302)
        Instance.objects.create(compute=self.host, name="db", uuid="00000000-0000-4000-8000-000000000002")
        scope = {"site": "Default", "customer": "", "cluster": "lab", "group": "Web & API"}

        def sample(rows, hosts, **kwargs):
            for row in rows:
                row.info = [1, 0, 2048, 2, 0]
                row.title = ""
                row.state_reason = None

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
            child = Instance.objects.create(compute=self.host, name="nested", uuid="nested", vm_group="Web & API / Child / Leaf")
            Instance.objects.create(compute=self.host, name="sibling", uuid="sibling", vm_group="Web & APIs")
            root = dict(scope, logical="1")
            del root["group"]
            logical = self.client.get(reverse("instances:index"), root)
            self.assertTrue(logical.context["group_overview"])
            self.assertEqual(logical.context["scope_title"], "lab / Logical")
            self.assertEqual(logical.context["fleet"]["running_cpus"], 8)
            self.assertNotContains(logical, 'aria-label="Cluster"')
            self.assertNotContains(logical, reverse("vmbackups:index") + "?")
            cluster = self.client.get(reverse("vmbackups:index"), {k: v for k, v in root.items() if k != "logical"})
            self.assertIn(child, [row.vm for row in cluster.context["coverage"]])
            self.assertTrue(self.client.get(reverse("vmbackups:index"), root).context["logical_root"])
            overview = self.client.get(reverse("instances:index"), scope)
            self.assertContains(overview, 'id="fleet-summary"')
            self.assertNotContains(overview, 'id="state-filter"')
            self.assertNotContains(overview, 'class="btn btn-outline-secondary" href="' + reverse("placement") + '?manage=')
            self.assertEqual(overview.context["fleet"]["running_cpus"], 4)
            self.assertContains(overview, "Virtual machines")
            listing = self.client.get(reverse("instances:index"), dict(scope, tab="vms"))
            self.assertCountEqual(listing.context["instances"], [self.vm, child])
            self.assertContains(listing, 'id="state-filter"')
            self.assertNotContains(listing, 'id="fleet-summary"')
            backups = self.client.get(reverse("vmbackups:index"), scope)
            self.assertContains(backups, "Virtual machines")
            self.assertCountEqual([row.vm for row in backups.context["coverage"]], [self.vm, child])
            self.assertEqual(backups.context["missing"], 2)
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
        self.assertEqual(self.host.placement, "IT / North / lab")
        self.assertTrue(Cluster.objects.get(name="lab", datacenter="North").contains(self.host))

    def test_create_an_empty_organization(self):
        url = reverse("placement")
        self.assertRedirects(self.client.post(url, {"datacenter": "East", "customer": "Acme", "new_org": ""}), url)
        self.assertContains(self.client.get(url), "site=East&amp;customer=Acme")
        self.host.refresh_from_db()
        self.assertEqual(self.host.customer, "")

    def test_language_preference_and_reset(self):
        url = reverse("accounts:profile")
        page = self.client.get(url)
        for field in ("personal-language", "personal-theme", "identity-title"):
            self.assertContains(page, f'id="{field}"')
        self.client.post(reverse("appsettings"), {"PANEL_LANGUAGE": "sv"})
        self.assertContains(self.client.get(url), 'lang="sv" data-panel-theme')
        self.client.post(url, {"personal_language": "de"})
        self.assertContains(self.client.get(url), 'lang="de" data-panel-theme')
        self.client.post(url, {"personal_language": ""})
        self.assertContains(self.client.get(url), 'lang="sv" data-panel-theme')

    @patch.object(Instance, "inst_xml", new_callable=PropertyMock)
    def test_machine_cpu_and_shared_port_are_advice_with_a_change(self, xml):
        from instances.models import SavedConfig

        xml.return_value = """<domain><os><type machine="pc-i440fx-10.0"/></os>
        <cpu mode="host-model"><feature name="avx" policy="require"/></cpu>
        <on_crash>destroy</on_crash><devices>
        <interface><virtualport type="openvswitch"><parameters interfaceid="shared-id"/></virtualport></interface>
        <channel><target name="org.qemu.guest_agent.0"/></channel></devices></domain>"""
        peer = Instance.objects.create(compute=self.host, name="peer", uuid="00000000-0000-4000-8000-000000000002")
        SavedConfig.note(peer, xml.return_value)
        url = reverse("tuning_review", args=[self.vm.pk])
        response = self.client.get(url)
        self.assertContains(response, "shared-id")
        self.assertContains(response, "avx")
        self.assertContains(response, "pc-i440fx-10.0")
        self.assertContains(response, "data-remediate", count=3)
        SavedConfig.note(peer, xml.return_value.replace("shared-id", "unique-id"))
        self.assertNotContains(self.client.get(url), "shared-id")

    def test_windows_findings_and_sustained_pressure(self):
        from instances.tests.findings import findings, pressure

        xml = """<domain><description>Windows Domain Server 2022</description>
        <on_crash>restart</on_crash><devices><video><model type="cirrus"/></video>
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
        self.assertContains(self.client.get(url, {"tab": "hosts"}, follow=True), "72%")
        review = reverse("tuning_review", args=[self.vm.pk])
        self.assertContains(self.client.get(url, {"tab": "resources"}), review + "?tab=resources")
        self.assertEqual(self.client.get(review, {"tab": "resources"}).status_code, 200)
        now = int(timezone.now().timestamp())
        self.vm.tuning_samples = [[now - 900 + 300*i, 290_000_000_000*i, 1, 5] for i in range(4)]
        self.vm.save(update_fields=["tuning_samples"])
        result = self.client.get(review, {"tab": "resources"})
        self.assertEqual([row.kind for row in result.context["visible"]], ["CPU", "RAM"])
        self.assertContains(result, "Short of memory")
        self.assertContains(result, 'data-level="warning"', count=2)
        self.assertContains(self.client.get(url), 'id="health-group"')
        # acknowledged by its signature, whatever its title says
        sign = result.context["visible"][0].signature
        self.client.post(review + "?tab=resources", {"action": "ack", "signature": sign})
        self.vm.refresh_from_db()
        self.assertEqual(self.vm.tuning_ack, {"CPU": sign})
        result = self.client.get(review, {"tab": "resources"})
        self.assertEqual([row.kind for row in result.context["visible"]], ["RAM"])
        self.assertEqual([row.kind for row in result.context["muted"]], ["CPU"])
        xml.assert_not_called()
        xml.return_value = "<domain><devices/></domain>"
        self.assertFalse(any(row.kind in ("CPU", "RAM")
                             for row in self.client.get(review).context["visible"]))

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
        self.assertContains(self.client.get(reverse("index")), reverse("instances:instance", args=[self.vm.pk]) + "#migrate")
        other.maintenance_since = timezone.now()
        other.save()
        self.assertNotContains(self.client.get(reverse("index")), reverse("instances:instance", args=[self.vm.pk]) + "#migrate")
        self.assertContains(self.client.get(reverse("inventory")), "example")
        self.client.force_login(get_user_model().objects.create_user("plain"))
        self.assertNotContains(self.client.get(reverse("inventory")), "example")
        self.assertEqual(self.client.get(reverse("tuning_review", args=[self.vm.pk])).status_code, 403)
