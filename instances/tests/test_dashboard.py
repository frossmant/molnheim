import io
import json
import tempfile
import zipfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import PropertyMock, patch

from lxml import html
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from appsettings.models import AppSettings
from computes.models import Compute
from instances.models import HostSample, Instance, MonitorEvent, PowerSchedule, VMProfile, VMSample
from instances.monitoring import certificates, record, sample
from instances.schedules import run_schedules
from instances.views.manage import snapshot_tree
from operations.models import Operation


class DashboardTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("secret-user", "secret@example.com", "x")
        self.client.force_login(self.admin)
        self.host = Compute.objects.create(name="private-host", hostname="192.0.2.1", type=4, login="root", password="secret-pass")
        self.vm = Instance.objects.create(compute=self.host, name="private-vm", uuid="00000000-0000-4000-8000-000000000001")
        self.url = reverse("instances:manage", args=[self.vm.pk])

    def test_alarm_lifecycle_and_permissions(self):
        from instances.models import HostAlarm

        url = reverse("alarms")
        with patch("instances.monitoring.alert") as notify:
            record(self.host, {"storage": 99})
            alarm = HostAlarm.objects.get()
            self.assertRedirects(self.client.get(url), reverse("attention"))
            self.assertRedirects(self.client.get(url + "?delivery=failed"), reverse("notify:sent"))
            self.assertContains(self.client.get(reverse("attention")), "STORAGE at 99%")
            activity = self.client.get(reverse("activity"))
            self.assertContains(activity, 'data-alarms="1"')
            self.assertContains(activity, f'data-notice="alarm-{alarm.pk}"')
            self.client.post(url, {"action": "ack", "id": alarm.pk})
            self.assertContains(self.client.get(reverse("activity")), 'data-alarms="0"')
            page = self.client.get(reverse("attention"))  # it moves to the end of the page
            self.assertEqual((page.context["total"], list(page.context["acknowledged"])), (0, [alarm]))
            self.assertContains(page, 'value="resolve"', count=1)
            record(self.host, {"cpu": 10})
            record(self.host, {"storage": 96})
            alarm.refresh_from_db()
            self.assertEqual(alarm.acknowledged_by, self.admin)
            self.assertIsNone(alarm.resolved_at)
            self.assertEqual(notify.call_count, 1)
            record(self.host, {"storage": 25})
            alarm.refresh_from_db()
            self.assertIsNotNone(alarm.resolved_at)
            self.assertEqual(list(self.client.get(reverse("attention")).context["recovered"]), [alarm])
            self.assertEqual(notify.call_count, 2)
            record(self.host, {"storage": 99})
            fresh = HostAlarm.objects.get(resolved_at=None)
            self.assertIsNone(fresh.acknowledged_at)
            self.assertEqual(notify.call_count, 3)
        self.client.force_login(get_user_model().objects.create_user("viewer"))
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, {"action": "ack", "id": fresh.pk}).status_code, 403)

    def test_alarm_sensor_recovery_requires_that_sensor(self):
        from instances.models import HostAlarm

        sensor = dict(source="ipmi", name="CPU", value=96, unit="°C", status="critical", alarm=True)
        record(self.host, {}, {"readings": [sensor]})
        record(self.host, {}, {"readings": [dict(sensor, name="Board", alarm=False)]})
        self.assertEqual(HostAlarm.objects.filter(resolved_at=None).count(), 1)
        record(self.host, {}, {"readings": [dict(sensor, alarm=False, value=40)]})
        self.assertFalse(HostAlarm.objects.filter(resolved_at=None).exists())

    def test_dashboard_counts(self):
        HostSample.objects.create(compute=self.host, online=True)
        Instance.objects.create(compute=self.host, name="template", is_template=True, uuid="template")
        Instance.objects.create(compute=self.host, name="off", uuid="off")
        page = self.client.get("/")
        self.assertEqual(page.context["instance_count"], 2)
        self.assertEqual((page.context["online"], page.context["offline"]), (1, 0))
        states = {str(self.host.pk): {"ok": True, "vms": {self.vm.uuid: ["private-vm", 1], "off": ["off", 5]}}}
        with patch("instances.views.utils.vm_states", return_value=states):
            counts = self.client.get(reverse("instances:states"), {"counts": 1}).json()
            self.assertEqual(counts, {"online": 1, "offline": 1, "paused": 0, "unknown": 0})

    def test_event_columns(self):
        MonitorEvent.objects.create(subject="host-a / guest-a", detail="Storage unavailable", warning=True)
        page = html.fromstring(self.client.get("/").content)
        table, = page.xpath("//section[@data-widget='System events']//table")
        self.assertEqual(table.xpath("thead/tr/th/text()"), ["Time", "Target", "Message"])
        cells = table.xpath("tbody/tr[1]/td")
        self.assertTrue(cells[0].xpath("time/@datetime"))
        self.assertEqual([cell.text_content() for cell in cells[1:]], ["host-a / guest-a", "Storage unavailable"])
        self.assertIn("text-danger-emphasis", cells[2].get("class"))

    def test_events_that_repeat_are_one_row(self):
        from instances.dashboard import folded

        def row(kind, at, detail, job=None):
            return kind, at, "vm", detail, False, job
        rows = folded([row("change", 9, "backed up"), row("job", 8, "Backup", 2), row("change", 7, "backed up"), row("change", 6, "edited"),
                       row("change", 5, "backed up"), row("job", 4, "Backup", 1)])
        self.assertEqual([(one["kind"], one["at"], one["detail"], one["count"], one["since"], one["job"]) for one in rows],
                         [("change", 9, "backed up", 2, 7, None), ("job", 8, "Backup", 2, 4, 2), ("change", 6, "edited", 1, 6, None),
                          ("change", 5, "backed up", 1, 5, None)])
        for _ in range(3):
            MonitorEvent.objects.create(subject="host-a", detail="Storage unavailable", warning=True)
        page = html.fromstring(self.client.get("/").content)
        (row,) = page.xpath("//tr[@data-kind='alarm']")
        self.assertIn("×3 · since", row.text_content())

    def test_an_action_is_one_row_in_plain_words(self):
        from django.test import RequestFactory
        from logs.audit import audit, write

        request = RequestFactory().post("/")
        request.user = get_user_model().objects.filter(is_superuser=True).first()
        with audit(request, None, "Network lan", "autostart on"):
            pass
        write("cron", "host-a", "web", "VM web: power off", True)
        page = html.fromstring(self.client.get("/").content)
        rows = [" ".join(row.text_content().split()) for row in page.xpath("//tr[@data-kind='change']")]
        self.assertTrue(any(row.endswith("web Power off") for row in rows))
        self.assertEqual(sum("Network lan" in row for row in rows), 1)
        self.assertTrue(any("Network lan Autostart turned on" in row for row in rows))

    def test_refresh_across_ranges(self):
        for key, hours in [("live", 0.5), ("1", 1), ("24", 24), ("168", 168), ("720", 720), ("8760", 8760)]:
            with self.subTest(key=key):
                response = self.client.get("/", {"hours": key, "refresh": "10", "host": "all"})
                self.assertEqual(response.context["hours"], hours)
                page = html.fromstring(response.content)
                self.assertEqual(page.xpath("//select[@name='hours']/option[@selected]/@value"), [key])
                self.assertEqual(page.xpath("//select[@name='refresh' and not(@hidden)]/option[@selected]/@value"), ["10"])
                self.assertEqual(page.xpath("//div[@data-live]/@data-hours"), [str(hours)])
                self.assertTrue(page.xpath("//div[@data-url and @data-segments]"))

    def test_retention_and_history(self):
        from instances.monitoring import retain_history

        now = timezone.now().replace(minute=50, second=0, microsecond=0)
        for days, minutes in [(366, 0), (40, 20), (40, 10), (9, 0), (2, 15), (2, 10)]:
            row = HostSample.objects.create(compute=self.host, online=True, cpu=minutes)
            HostSample.objects.filter(pk=row.pk).update(at=now - timedelta(days=days, minutes=minutes))
        retain_history(now)
        retain_history(now)
        self.assertEqual(HostSample.objects.filter(archived=False).count(), 2)
        self.assertEqual(list(HostSample.objects.filter(archived=True).order_by("at").values_list("cpu", flat=True)), [10, 0])
        for hours, count in [(168, 2), (720, 3), (8760, 4)]:
            response = self.client.get("/", {"hours": hours, "host": self.host.pk})
            self.assertEqual(len(response.context["chosen"][0].history), count)

    def test_default_range_and_refresh(self):
        page = html.fromstring(self.client.get("/", {"refresh": 30}).content)
        self.assertEqual(page.xpath("//select[@name='hours']/option[@selected]/@value"), ["live"])
        self.assertEqual(page.xpath("//select[@name='refresh']/option[@selected]/@value"), ["30"])
        self.assertEqual(self.client.get("/", {"host": "none"}).context["chosen"], [])

    def test_each_host_has_a_card_with_the_last_day(self):
        now = timezone.now()
        HostSample.objects.all().delete()
        for hours, cpu, disk in ((23, 10, 0), (22.9, 30, 40), (2, 50, 10), (1.7, None, 20), (0, 62, 80), (30, 99, 999)):
            row = HostSample.objects.create(compute=self.host, online=True, cpu=cpu, memory=50, disk_io=disk)
            HostSample.objects.filter(pk=row.pk).update(at=now - timedelta(hours=hours))
        response = self.client.get("/")
        host, = response.context["hosts"]
        self.assertEqual(response.context["chosen"], [])
        cpu, memory, disk = host.meters
        self.assertEqual((cpu["value"], memory["value"], disk["value"]), (62, 50, 80))
        self.assertEqual((disk["peak"], disk["width"]), (80, 100))  # to its own largest, without the older 999
        self.assertEqual([round(value) for value in host.slots["cpu"].values()][-1], 62)
        page = html.fromstring(response.content)
        self.assertEqual(len(page.xpath("//label[contains(@class, 'host-card')]//span[@class='level-meter']")), 3)
        self.assertFalse(page.xpath("//div[@data-live]"))

    def test_graph_host_selection(self):
        other = Compute.objects.create(name="second", hostname="192.0.2.2", type=4)
        for ids, expected in [([], 0), (["all"], 2), ([other.pk], 1), ([self.host.pk, other.pk], 2)]:
            response = self.client.get(reverse("index"), {"host": ids, "hours": 1})
            self.assertEqual(len(response.context["chosen"]), expected)
            self.assertEqual(response.context["hours"], 1)
            self.assertContains(response, 'type="checkbox" name="host" form="host-filters"', count=2)

    @patch("instances.monitoring.alert")
    def test_transitions_and_private_diagnostics(self, alert):
        AppSettings.objects.filter(key="HOST_CPU_LIMIT").update(value="75")
        for values in ({"cpu": 76}, {"cpu": 78}, None, None, {"cpu": 40}):
            record(self.host, values)
        self.assertEqual([(call.kwargs["event"], call.kwargs["resolved"]) for call in alert.call_args_list],
                         [("host.usage", False), ("host.offline", False), ("host.usage", True), ("host.offline", True)])
        page = self.client.get("/", {"host": "all"})
        self.assertContains(page, "CPU at 76%")
        self.assertContains(page, "Host unreachable")
        self.assertContains(page, "data-segments=")
        self.assertContains(page, "data-live")
        response = self.client.get("/diagnostics.zip")
        self.assertIn("no-store", response["Cache-Control"])
        with zipfile.ZipFile(io.BytesIO(response.content)) as bundle:
            self.assertEqual(json.loads(bundle.read("hosts.json"))[0]["cpu"], 40)
            for name in bundle.namelist():
                for text in (b"secret", b"private", b"192.0.2.1"):
                    self.assertNotIn(text, bundle.read(name))

    @patch("instances.monitoring.read", return_value={"storage": 99})
    def test_sample_cadence(self, read):
        sample()
        sample()
        read.assert_called_once()
        self.assertEqual(HostSample.objects.get().warnings, ["storage"])

    def test_owner_scope(self):
        self.client.force_login(get_user_model().objects.create_user("plain"))
        self.assertNotContains(self.client.get("/"), "private")
        self.assertEqual(self.client.get("/diagnostics.zip").status_code, 403)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"action": "baseline"}).status_code, 403)

    def test_certificate_expiry(self):
        with tempfile.TemporaryDirectory() as tmp, self.settings(BASE_DIR=Path(tmp)):
            cert = Path(tmp) / "config/tls/panel.crt"
            cert.parent.mkdir(parents=True)
            cert.write_bytes(b"test")
            with patch("instances.monitoring.x509.load_pem_x509_certificates") as load:
                load.return_value = [load.return_value]
                load.return_value[0].not_valid_after_utc = timezone.now() + timedelta(days=4)
                self.assertIn("panel.crt expires", certificates(timezone.now())[0])

    def test_daily_schedule_and_expired_window(self):
        when = timezone.now() + timedelta(hours=1)
        result = self.client.post(self.url, {"action": "schedule", "power": "reboot", "daily": "on",
                                            "due": when.strftime("%Y-%m-%dT%H:%M")})
        self.assertEqual(result.status_code, 302)
        PowerSchedule.objects.update(due=timezone.now() - timedelta(seconds=5))
        run_schedules()
        run_schedules()
        self.assertEqual(Operation.objects.get(kind="panel.change").result["action"], "schedule reboot")
        self.assertEqual(Operation.objects.filter(kind="instance.reboot").count(), 1)
        self.assertGreater(PowerSchedule.objects.get().due, timezone.now())
        PowerSchedule.objects.update(due=timezone.now() - timedelta(hours=1))
        run_schedules()
        self.assertEqual(Operation.objects.count(), 2)
        self.assertIn("missed", MonitorEvent.objects.get().detail)

    def test_revoked_owner(self):
        PowerSchedule.objects.create(due=timezone.now(), action="start", instance=self.vm, uuid=self.vm.uuid, owner=self.admin)
        self.admin.is_superuser = False
        self.admin.save()
        run_schedules()
        self.assertFalse(Operation.objects.exists())
        self.assertFalse(PowerSchedule.objects.exists())

    @patch.object(Instance, "snapshots", new_callable=PropertyMock, return_value=[])
    @patch("instances.views.manage.configuration", return_value={"CPU": 2})
    def test_admin_tools(self, config, snaps):
        page = reverse("instances:instance", args=[self.vm.pk])
        self.assertRedirects(self.client.get(self.url), page + "#options", fetch_redirect_response=False)
        refused = self.client.post(self.url, {"action": "cloud", "cloud": "bad"})
        self.assertRedirects(refused, page + "#cloud-init", fetch_redirect_response=False)
        self.assertIn("YAML mapping", str(list(get_messages(refused.wsgi_request))[0]))
        self.assertEqual(self.client.session[f"cloud-init-{self.vm.pk}"], "bad")  # shown again, to correct it
        form = {"cloud": "#cloud-config\npackages: [curl]"}
        for action, data in (("cloud", form), ("notes", {"notes": "private text"}), ("keep", {"keep": 3})):
            self.assertEqual(self.client.post(self.url, {"action": action, **data}).status_code, 302)
        profile = VMProfile.objects.get()  # each form saves its own part
        self.assertEqual((profile.keep, profile.notes, profile.cloud), (3, "private text", form["cloud"]))
        response = self.client.get(self.url + "?download=user-data")
        self.assertEqual(response.content.decode(), form["cloud"])
        self.assertIn("attachment", response["Content-Disposition"])
        from vrtManager.tests.test_cloud_init_seed import read_iso
        label, files = read_iso(self.client.get(self.url + "?download=seed").content)
        self.assertEqual(label, "cidata")
        self.assertEqual(files["user-data"], form["cloud"])
        self.assertEqual(json.loads(files["meta-data"])["instance-id"], self.vm.uuid)

    def test_scheduled_tasks_shows_the_schedules_of_the_vm(self):
        from instances.models import SnapshotPolicy

        page = reverse("instances:scheduled", args=[self.vm.pk])
        for name, chosen in (("nightly", True), ("other", False)):
            policy = SnapshotPolicy.objects.create(name=name, time="02:00", owner=self.admin)
            if chosen:
                policy.instances.add(self.vm)
        self.client.post(self.url, {"action": "schedule", "power": "start", "due": "2099-01-01T03:00"}, HTTP_REFERER="http://testserver" + page)
        response = self.client.get(page)
        self.assertContains(response, "nightly")
        self.assertNotContains(response, "other")
        self.assertContains(response, 'value="cancel"')
        self.assertEqual(response["X-Frame-Options"], "DENY")
        self.assertEqual(self.client.get(page + "?panel=1")["X-Frame-Options"], "SAMEORIGIN")
        self.assertNotContains(self.client.get(page + "?panel=1"), "molnheim-nav")
        self.client.force_login(get_user_model().objects.create_user("plain"))
        self.assertEqual(self.client.get(page).status_code, 403)

    def test_the_levels_go_from_the_organizations_to_the_hosts(self):
        from instances.models import PoolSample

        Compute.objects.filter(pk=self.host.pk).update(customer="Acme", datacenter="North", cluster="A")
        near = Compute.objects.create(name="near", hostname="192.0.2.2", type=4, login="r", password="x", customer="Acme", datacenter="North", cluster="A")
        far = Compute.objects.create(name="far", hostname="192.0.2.3", type=4, login="r", password="x", customer="Other", datacenter="South", cluster="B")
        for host, cpu, cores in ((self.host, 10, 30), (near, 90, 10), (far, 50, 8)):
            HostSample.objects.create(compute=host, online=True, cpu=cpu, memory=50, cores=cores, ram=100, disk_io=6.25, disk_iops=100)
            PoolSample.objects.create(compute=host, name="nas", day=timezone.localdate(), capacity=1000, used=400)
        level = self.client.get("/").context["level"]
        self.assertEqual([(card["name"], card["hosts"], card["vms"]) for card in level["cards"]], [("Acme", 2, 1), ("Other", 1, 0)])
        acme = level["cards"][0]["use"]
        self.assertEqual((acme["cpu"], acme["cores"], acme["memory"], acme["ram"]), (30, 40, 50, 200))  # each host by its size
        self.assertEqual((acme["capacity"], acme["used"]), (1000, 400))  # one share, on both hosts
        site = self.client.get("/", {"customer": "Acme"})
        self.assertEqual([card["name"] for card in site.context["level"]["cards"]], ["North"])
        self.assertContains(site, "customer=Acme&amp;site=North")
        last = self.client.get("/", {"customer": "Acme", "site": "North", "cluster": "A"})
        self.assertEqual({host.name for host in last.context["hosts"]}, {"private-host", "near"})
        row, = last.context["level"]["cards"]  # the cluster itself
        self.assertEqual(row["url"], "")
        self.assertEqual({chart["metric"]: chart["now"] for chart in row["charts"]}, {"cpu": 30, "memory": 50, "disk_io": 12.5, "storage": 40})
        self.assertEqual([len(chart["points"]) for chart in row["charts"]], [1, 1, 1, 1])
        self.assertContains(last, "200 IOPS · Peak 12.5 MB/s")  # of both hosts
        self.assertContains(last, "30 CPUs")
        self.assertContains(last, 'data-widget="Host health"')
        self.assertEqual(self.client.get("/", {"customer": "Nobody"}).status_code, 200)

    def test_the_heatmap_has_the_busiest_then_all_of_a_level(self):
        Compute.objects.filter(pk=self.host.pk).update(customer="Acme", datacenter="North", cluster="A")
        busy = Instance.objects.create(compute=self.host, name="busy", uuid="heat-1")
        elsewhere = Compute.objects.create(name="far", hostname="192.0.2.3", type=4, login="r", password="x", customer="Other", datacenter="South", cluster="B")
        VMSample.objects.create(instance=busy, at=timezone.now(), cpu=90, memory=None, held=40)
        VMSample.objects.create(instance=busy, at=timezone.now() - timedelta(hours=2), cpu=1)
        heat = self.client.get("/").context["heat"]
        (name, (cell,)), = heat["groups"]  # the one with a reading
        self.assertEqual((name, cell["name"], cell["cpu"], cell["memory"], cell["held"], cell["step"]), ("", "busy", 90, 40, True, 6))
        heat = self.client.get("/", {"customer": "Acme", "site": "North", "cluster": "A"}).context["heat"]
        (name, cells), = heat["groups"]
        self.assertEqual((name, [one["name"] for one in cells]), (self.host.name, ["busy", self.vm.name]))
        self.assertFalse(self.client.get("/", {"customer": "Nobody"}).context["heat"]["total"])
        elsewhere.delete()  # the only cluster there is: the first page is that one's
        page = self.client.get("/").context
        self.assertEqual((page["level"]["depth"], [card["name"] for card in page["level"]["cards"]]), (0, ["A"]))
        self.assertEqual([name for name, _cells in page["heat"]["groups"]], [self.host.name])
        self.client.force_login(get_user_model().objects.create_user("sees-none"))
        self.assertFalse(self.client.get("/").context["heat"]["total"])

    def test_a_finding_shows_the_job_that_works_on_its_vm(self):
        from operations.claims import instance_key

        Instance.objects.filter(pk=self.vm.pk).update(agent_issue="missing")
        page = reverse("attention")
        self.assertNotContains(self.client.get(page), "data-working")
        op = Operation.objects.create(kind="backup.create", resource=instance_key(self.vm.uuid), resource_label="private-host/private-vm",
                                      state=Operation.RUNNING, progress_done=1, progress_total=4)
        response = self.client.get(page)
        self.assertContains(response, "Backup in progress")
        self.assertContains(response, reverse("operations:job", args=[op.pk]))
        Operation.objects.update(state=Operation.SUCCEEDED)
        self.assertNotContains(self.client.get(page), "data-working")

    def test_review_only_old_internal_leaves(self):
        snaps = [{"name": "new", "current": True}, {"name": "remote", "external": True},
                 {"name": "leaf", "parent": "root"}, {"name": "root", "children": 1}]
        rows = snapshot_tree(snaps, 1)
        self.assertEqual([s["name"] for s, _, review in rows if review], ["leaf"])
        self.assertIn("└", rows[-1][1])


class ResolveAlarmTests(TestCase):
    def test_an_alarm_no_reading_clears_is_closed_by_hand(self):
        from instances.models import HostAlarm
        from logs.models import Logs

        host = Compute.objects.create(name="alarm-host", hostname="alarm", login="", type=1)

        def read(name, alarm):
            record(host, {}, {"faults": [], "readings": [
                {"source": "disk", "name": name, "value": 80, "unit": "°C", "alarm": alarm, "status": "hot"}]})

        read("sda", True)
        read("sdb", False)  # sda was replaced: nothing reads it any more
        old = HostAlarm.objects.get(resolved_at=None)
        post = {"id": old.pk, "action": "resolve"}
        self.client.force_login(get_user_model().objects.create_user("alarm-user", password="x"))
        self.assertEqual(self.client.post(reverse("alarms"), post).status_code, 403)
        self.client.force_login(get_user_model().objects.create_superuser("alarm-admin", "a@example.com", "x"))
        self.assertContains(self.client.get(reverse("attention")), 'value="resolve"')
        for _ in range(2):  # a second one changes and logs nothing
            self.assertRedirects(self.client.post(reverse("alarms"), post), reverse("attention"))
        self.assertFalse(HostAlarm.objects.filter(resolved_at=None).exists())
        self.assertEqual(Logs.objects.filter(message__endswith="resolve", success=True).count(), 1)
        self.assertEqual(self.client.post(reverse("alarms"), {"id": 0, "action": "resolve"}).status_code, 404)
        read("sda", True)  # still there: a new alarm
        self.assertNotEqual(HostAlarm.objects.get(resolved_at=None).pk, old.pk)
