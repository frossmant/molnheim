import re
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone as django_timezone
from django.utils import translation

from operations import jobs
from operations.jobs import Outcome
from operations.models import Claim, Operation, WorkerLease
from operations.templatetags.operations import STATE_COLORS, STATE_LABELS, state_color, state_label
from operations.tests import fakes
from operations.utils import say


class BusyMessageTestCase(SimpleTestCase):
    def test_the_state_of_the_job_in_the_way_is_named_in_the_users_language(self):
        from types import SimpleNamespace

        from operations.utils import busy_message
        op = Operation(kind="snapshot.create", state=Operation.RUNNING, created_at=django_timezone.now())
        with translation.override("tr"):
            text = busy_message(SimpleNamespace(blocker=op), SimpleNamespace(is_superuser=False, pk=1))
        self.assertIn(" çalışıyor ", text)
        self.assertNotIn("running", text)

    def test_the_job_in_the_way_is_named_with_what_it_works_on_to_who_may_see_it(self):
        from types import SimpleNamespace

        from operations.utils import busy_message
        op = Operation(kind="backup.verify", state=Operation.RUNNING, created_at=django_timezone.now(), user_id=2,
                       username="admin", resource_label="vm1 2026-11-19 16:00")
        text = busy_message(SimpleNamespace(blocker=op), SimpleNamespace(is_superuser=True, pk=1))
        self.assertTrue(text.startswith("Verify backup (vm1 2026-11-19 16:00) is running on this resource"), text)
        text = busy_message(SimpleNamespace(blocker=op), SimpleNamespace(is_superuser=False, pk=1))
        self.assertTrue(text.startswith("Verify backup is running on this resource"), text)
        # kept in an audit row, which a VM's owner may read
        text = busy_message(SimpleNamespace(blocker=op), SimpleNamespace(is_superuser=True, pk=1), named=False)
        self.assertTrue(text.startswith("Verify backup is running on this resource"), text)


class StateColorsTestCase(SimpleTestCase):
    def test_every_state_has_its_colour(self):
        # job_panel.test.js checks the same map in job_panel.js
        self.assertEqual(STATE_COLORS, {
            "queued": "secondary", "running": "primary", "cancelling": "info", "succeeded": "success",
            "failed": "danger", "cancelled": "secondary", "uncertain": "warning",
        })
        self.assertEqual(set(STATE_COLORS), {state for state, _label in Operation.STATES})
        self.assertEqual(state_color("failed"), "danger")

    def test_every_state_has_its_label(self):
        self.assertEqual({state: str(label) for state, label in STATE_LABELS.items()},
                         {state: state for state, _label in Operation.STATES})
        self.assertEqual(state_label("uncertain"), "uncertain")


class JobsPageTestCase(TransactionTestCase):
    def setUp(self):
        fakes.reset()
        U = get_user_model()
        self.user = U.objects.create_user("page_user", "p@example.com", "pw")
        self.admin = U.objects.create_superuser("page_admin", "a@example.com", "pw")
        self.op = jobs.submit("test.noop", self.user, {}, "key-00000001")

    def test_a_user_sees_own_jobs_only(self):
        other = get_user_model().objects.create_user("page_other", "o@example.com", "pw")
        self.client.force_login(other)
        self.assertNotContains(self.client.get(reverse("operations:jobs")), "No-op")
        self.assertEqual(self.client.get(reverse("operations:job", args=[self.op.pk])).status_code, 404)
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse("operations:jobs")), "No-op")

    def test_job_tabs_and_priority(self):
        self.client.force_login(self.admin)
        url = reverse("operations:jobs")
        def ids(**params):
            return [op.pk for op, row in self.client.get(url, params).context["rows"]]

        routine = Operation.objects.create(kind="panel.maintenance", state="succeeded", submission_key="routine")
        failed = Operation.objects.create(kind="panel.maintenance", state="failed", submission_key="problem")
        scheduled = Operation.objects.create(kind="backup.create", state="succeeded", params={"policy": 9}, submission_key="nightly")
        manual = Operation.objects.create(kind="backup.create", state="succeeded", params={"policy": None}, submission_key="manual")
        self.assertEqual(ids(), [self.op.pk, manual.pk, scheduled.pk, failed.pk])
        self.assertEqual(ids(tab="running"), [self.op.pk])
        self.assertEqual(ids(tab="system"), [failed.pk, routine.pk])
        self.assertEqual(ids(tab="failed"), [failed.pk])
        self.assertEqual(ids(tab="scheduled"), [scheduled.pk])
        self.client.force_login(self.user)
        self.assertEqual(ids(tab="system"), [self.op.pk])  # a user has no such tab: all of their own

    def test_phase_history_and_job_links(self):
        from types import SimpleNamespace
        WorkerLease.objects.create(holder="worker", host="host", heartbeat_at=django_timezone.now())
        Operation.objects.filter(pk=self.op.pk).update(worker="worker")
        ctx = jobs.Context(self.op, SimpleNamespace(identity="worker"))
        for phase in ("Preparing", "Preparing", "Transferring"):
            ctx.set_phase(phase)
        child = Operation.objects.create(parent=self.op, user=self.admin, kind="backup.verify",
                                         state=Operation.FAILED, submission_key="verification")
        url = reverse("operations:job", args=[self.op.pk])
        detail = reverse("operations:job", args=[child.pk])
        self.client.force_login(self.user)
        response = self.client.get(url)
        self.assertEqual([text for stamp, text in response.context["phases"]], ["Preparing", "Transferring"])
        self.assertNotContains(response, detail)
        self.assertEqual(self.client.post(reverse("operations:retry", args=[child.pk])).status_code, 404)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(url), detail)
        self.assertContains(self.client.get(detail), "Retry verification")
        self.assertEqual(self.client.post(reverse("operations:retry", args=[self.op.pk])).status_code, 403)
        with patch("operations.views.jobs_module.submit", return_value=self.op) as submit:
            response = self.client.post(reverse("operations:retry", args=[child.pk]), {"submission_key": "test-key"})
            self.assertRedirects(response, url)
            submit.assert_called_once_with(child.kind, self.admin, child.params, "test-key", parent=child)

    def test_transfer_estimate(self):
        from operations.templatetags.operations import transfer_estimate
        now = django_timezone.now()
        self.op.state = Operation.RUNNING
        self.op.started_at = now - timedelta(seconds=10)
        self.op.progress_done = 10240
        self.op.progress_total = 20480
        with patch("django.utils.timezone.now", return_value=now):
            self.assertIn("00:00:10", transfer_estimate(self.op))
            self.op.progress_at = now - timedelta(seconds=90)
            self.assertIn("No new progress", transfer_estimate(self.op))
            self.op.progress_at, self.op.progress_speed = now, 512.0
            self.assertIn("00:00:20 left", transfer_estimate(self.op))
            self.op.progress_speed = 0.5
            self.assertIn("Hardly any progress", transfer_estimate(self.op))
            self.op.state = Operation.SUCCEEDED
            self.assertFalse(transfer_estimate(self.op))

    def test_the_speed_follows_the_last_minute(self):
        now = django_timezone.now()
        op = Operation()
        self.assertIsNone(op.speed_after(100, now))
        for second in range(0, 600, 5):  # 10 a second, then 100
            at, done = now + timedelta(seconds=second), 10 * second if second < 300 else 3000 + 100 * (second - 300)
            op.progress_speed, op.progress_done, op.progress_at = op.speed_after(done, at), done, at
            if second == 295:
                self.assertAlmostEqual(op.progress_speed, 10)
        self.assertGreater(op.progress_speed, 95)
        self.assertIsNone(op.speed_after(0, now + timedelta(seconds=700)))  # another copy

    def test_search_across_columns(self):
        self.client.force_login(self.admin)
        url = reverse("operations:jobs")
        term = "No-op queued " + self.op.username + django_timezone.localtime(self.op.created_at).strftime(" %Y-%m-%d")
        self.assertEqual(self.client.get(url, {"q": term}).context["page"].paginator.count, 1)
        self.assertEqual(self.client.get(url, {"q": term + " failed"}).context["page"].paginator.count, 0)
        Operation.objects.filter(pk=self.op.pk).update(kind="panel.change", resource_label="Cluster Acme",
                                                       result={"action": "rename to Test"})
        self.assertEqual(self.client.get(url, {"q": "rename cluster acme"}).context["page"].paginator.count, 1)

    def test_superusers_filter_by_compute_and_state(self):
        self.client.force_login(self.admin)
        link = reverse("operations:job", args=[self.op.pk])
        self.assertContains(self.client.get(reverse("operations:jobs"), {"compute": "c"}), link)
        self.assertNotContains(self.client.get(reverse("operations:jobs"), {"state": "failed"}), link)

    def test_the_filters_show_while_there_is_a_job_to_filter(self):
        from lxml import html as lxml_html

        self.client.force_login(self.admin)
        page = lambda **query: lxml_html.fromstring(self.client.get(reverse("operations:jobs"), query).content)
        self.assertTrue(page().xpath("//form[@data-filter-form]"))
        self.assertFalse(page().xpath("//form[@data-filter-form]//a"))  # nothing to clear
        # none matches: the filters stay, with the way back
        self.assertTrue(page(state="failed").xpath("//form[@data-filter-form]//a[@href=$u]", u=reverse("operations:jobs")))
        Operation.objects.all().delete()
        self.assertFalse(page().xpath("//form[@data-filter-form]"))

    def test_a_job_links_what_it_works_on_to_who_may_see_it(self):
        from types import SimpleNamespace

        from accounts.models import UserInstance
        from computes.models import Compute
        from instances.models import Instance
        from operations.views import link_resources
        from vmbackups.models import BackupTarget

        host = Compute.objects.create(name="lk-host", hostname="192.0.2.9", login="", type=4)
        vm = Instance.objects.create(compute=host, name="lk-vm", uuid="00000000-0000-4000-8000-0000000000aa")
        target = BackupTarget.objects.create(name="lk-target")
        resources = [f"instance:{vm.uuid}", f"compute:{host.pk}", f"pool:{host.pk}:default", f"backup_target:{target.pk}",
                     "bulk_migrate", "instance:00000000-0000-4000-8000-0000000000bb", "compute:999"]
        ops = [SimpleNamespace(resource=r) for r in resources]
        link_resources(self.admin, ops)
        self.assertEqual([op.resource_url for op in ops], [
            reverse("instances:instance", args=[vm.pk]), reverse("overview", args=[host.pk]),
            None, reverse("vmbackups:target", args=[target.pk]), reverse("computes"), None, None])
        # a copy of the VM on another host has its UUID: neither is linked
        Instance.objects.create(compute=Compute.objects.create(name="lk-host2", hostname="192.0.2.10", login="",
                                                               type=4), name="lk-vm", uuid=vm.uuid)
        link_resources(self.admin, ops)
        self.assertIsNone(ops[0].resource_url)
        Instance.objects.filter(compute__name="lk-host2").delete()
        # an owner: their VM's page only
        UserInstance.objects.create(user=self.user, instance=vm)
        ops = [SimpleNamespace(resource=r) for r in resources]
        link_resources(self.user, ops)
        self.assertEqual([op.resource_url for op in ops], [reverse("instances:instance", args=[vm.pk])] + [None] * 6)

    def test_a_finished_job_opens_what_it_made(self):
        from lxml import html as lxml_html

        self.client.force_login(self.user)
        page = lambda: lxml_html.fromstring(self.client.get(reverse("operations:job", args=[self.op.pk])).content)
        self.assertFalse(page().xpath("//a[@href='/instances/7/']"))
        jobs.finish(self.op, Outcome(Operation.SUCCEEDED, result={"open": "/instances/7/"}))
        self.assertEqual(page().xpath("normalize-space(//a[@href='/instances/7/'])"), "Open")

    def test_host_and_user_filters_match_part_of_the_name(self):
        self.client.force_login(self.admin)
        link = reverse("operations:job", args=[self.op.pk])
        for filters in ({"compute": "C"}, {"username": "PAGE_U"}):
            self.assertContains(self.client.get(reverse("operations:jobs"), filters), link)
        self.assertNotContains(self.client.get(reverse("operations:jobs"), {"username": "other"}), link)

    def test_resolve_needs_a_superuser_an_outcome_and_a_note(self):
        jobs.finish(self.op, Outcome(Operation.UNCERTAIN, error=say("check")))
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(reverse("operations:resolve", args=[self.op.pk]),
                                          {"outcome": "failed", "note": "x"}).status_code, 403)
        self.client.force_login(self.admin)
        self.client.post(reverse("operations:resolve", args=[self.op.pk]), {"outcome": "failed", "note": ""})
        self.assertTrue(Claim.objects.filter(operation=self.op).exists())
        self.client.post(reverse("operations:resolve", args=[self.op.pk]), {"outcome": "failed", "note": "checked"})
        self.assertFalse(Claim.objects.filter(operation=self.op).exists())

    def test_the_detail_shows_what_recovery_saw_escaped(self):
        Operation.objects.filter(pk=self.op.pk).update(error=say("<script>x</script>"), phase="Waiting for recovery",
                                                       state=Operation.UNCERTAIN)
        self.client.force_login(self.user)
        response = self.client.get(reverse("operations:job", args=[self.op.pk]))
        self.assertNotContains(response, "<script>x</script>")
        self.assertContains(response, "Waiting for recovery")

    def test_the_detail_shows_the_results_warning_escaped(self):
        Operation.objects.filter(pk=self.op.pk).update(result={"warning": say("not <b>thawed</b>")},
                                                       state=Operation.SUCCEEDED)
        self.client.force_login(self.user)
        response = self.client.get(reverse("operations:job", args=[self.op.pk]))
        self.assertContains(response, "not &lt;b&gt;thawed&lt;/b&gt;")

    def test_pagination_keeps_the_filters(self):
        for i in range(51):
            Operation.objects.create(kind="test.noop", user=self.user, username="page_user",
                                     submission_key=f"page-{i:08d}", resource="r", resource_label="c/vm")
        self.client.force_login(self.admin)
        response = self.client.get(reverse("operations:jobs"), {"compute": "c"})
        self.assertContains(response, "compute=c")
        self.assertContains(response, "page=2")

    def _pages_seen_by(self, user):
        Operation.objects.filter(pk=self.op.pk).update(resource_label="molnheim-test-host/molnheim-test-vm")
        self.client.force_login(user)
        return [self.client.get(reverse("operations:jobs")), self.client.get(reverse("operations:job", args=[self.op.pk]))]

    def test_a_plain_owner_sees_only_the_vm_name(self):
        for response in self._pages_seen_by(self.user):
            self.assertContains(response, "molnheim-test-vm")
            self.assertNotContains(response, "molnheim-test-host")

    def test_users_who_may_see_hosts_see_the_compute_name(self):
        self.user.user_permissions.add(Permission.objects.get(codename="view_instances",
                                                              content_type__app_label="instances"))
        for response in self._pages_seen_by(self.user) + self._pages_seen_by(self.admin):
            self.assertContains(response, "molnheim-test-host")
            self.assertContains(response, "molnheim-test-vm")

    def test_the_list_wraps_a_resource_after_its_slash_only(self):
        Operation.objects.filter(pk=self.op.pk).update(resource_label="molnheim-test-host/molnheim-test-<vm>")
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse("operations:jobs")),
                            '<span class="text-nowrap">molnheim-test-host</span>/<wbr>'
                            '<span class="text-nowrap">molnheim-test-&lt;vm&gt;</span>')

    @override_settings(TIME_ZONE="Europe/Istanbul")
    def test_dates_are_for_the_browser_to_show_in_its_time_zone(self):
        at = datetime(2026, 10, 13, 20, 4, 0, 801375, tzinfo=timezone.utc)
        Operation.objects.filter(pk=self.op.pk).update(created_at=at, started_at=at, finished_at=at,
                                                       state=Operation.SUCCEEDED)
        self.client.force_login(self.admin)
        for page, precision, title in ((reverse("operations:jobs"), "m", "2026-10-13 20:04 UTC"),
                                       (reverse("operations:job", args=[self.op.pk]), "s", "2026-10-13 20:04:00 UTC")):
            self.assertContains(self.client.get(page), f'<time datetime="2026-10-13T20:04:00+00:00" data-local="{precision}" title="{title}">')

    def test_the_list_shows_and_sorts_by_how_long_a_job_ran(self):
        at = datetime(2026, 10, 13, 20, 4, 0, tzinfo=timezone.utc)
        Operation.objects.filter(pk=self.op.pk).update(created_at=at, started_at=at, finished_at=at + timedelta(minutes=4), state=Operation.SUCCEEDED)
        short = Operation.objects.create(kind=self.op.kind, user=self.user, username=self.user.username, state=Operation.SUCCEEDED,
                                         started_at=at, finished_at=at + timedelta(seconds=7))
        self.client.force_login(self.admin)
        response = self.client.get(reverse("operations:jobs") + "?sort=ran")
        self.assertContains(response, "<td class=\"small d-none d-md-table-cell\">7 seconds</td>", html=True)
        self.assertContains(response, "4\xa0minutes")
        self.assertEqual([op.pk for op, row in response.context["rows"]], [short.pk, self.op.pk])
        response = self.client.get(reverse("operations:jobs") + "?sort=-ran")
        self.assertEqual([op.pk for op, row in response.context["rows"]], [self.op.pk, short.pk])
        # one that runs: so far; one that waits: none
        now = datetime.now(timezone.utc)
        Operation.objects.filter(pk=self.op.pk).update(started_at=now - timedelta(minutes=2, seconds=5), finished_at=None, state=Operation.RUNNING)
        Operation.objects.filter(pk=short.pk).update(started_at=None, finished_at=None, state=Operation.QUEUED)
        response = self.client.get(reverse("operations:jobs"))
        self.assertContains(response, "2\xa0minutes")
        self.assertContains(response, '<td class="small d-none d-md-table-cell">—</td>', html=True)

    def test_the_job_page_shows_how_long_it_waited_and_ran(self):
        at = datetime(2026, 10, 13, 20, 4, 0, tzinfo=timezone.utc)
        Operation.objects.filter(pk=self.op.pk).update(created_at=at, started_at=at + timedelta(seconds=3),
                                                       finished_at=at + timedelta(minutes=4, seconds=3),
                                                       state=Operation.SUCCEEDED)
        self.client.force_login(self.user)
        response = self.client.get(reverse("operations:job", args=[self.op.pk]))
        self.assertContains(response, "queued for 3 seconds")
        self.assertContains(response, "ran for 4\xa0minutes")
        # cancelled while queued: it never started
        Operation.objects.filter(pk=self.op.pk).update(started_at=None, state=Operation.CANCELLED)
        response = self.client.get(reverse("operations:job", args=[self.op.pk]))
        self.assertNotContains(response, "queued for")
        self.assertNotContains(response, "ran for")
        self.assertContains(response, "Finished")

    def test_list_and_detail_refresh_while_a_job_is_active(self):
        self.client.force_login(self.user)
        pages = (reverse("operations:jobs"), reverse("operations:job", args=[self.op.pk]))
        for url in pages:  # the job is queued
            self.assertContains(self.client.get(url), 'id="follow-active-jobs"')
        Operation.objects.filter(pk=self.op.pk).update(state=Operation.SUCCEEDED)
        for url in pages:
            self.assertNotContains(self.client.get(url), 'id="follow-active-jobs"')

    def test_list_and_detail_show_a_state_badge(self):
        Operation.objects.filter(pk=self.op.pk).update(state=Operation.FAILED, error=say("disk busy"))
        self.client.force_login(self.admin)
        for response in (self.client.get(reverse("operations:jobs")),
                         self.client.get(reverse("operations:job", args=[self.op.pk]))):
            self.assertContains(response, '<span class="vm-state vm-state-danger"><span class="job-state">failed</span></span>')
        detail = self.client.get(reverse("operations:job", args=[self.op.pk]))
        self.assertContains(detail, 'class="alert alert-danger"')

    def test_the_list_shows_the_phase_while_active_and_the_error_after_a_failure(self):
        Operation.objects.filter(pk=self.op.pk).update(state=Operation.RUNNING, phase="Copying", error=say(""))
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse("operations:jobs")), "Copying")
        Operation.objects.filter(pk=self.op.pk).update(state=Operation.SUCCEEDED)
        self.assertNotContains(self.client.get(reverse("operations:jobs")), "Copying")
        Operation.objects.filter(pk=self.op.pk).update(state=Operation.FAILED, error=say("x" * 200))
        response = self.client.get(reverse("operations:jobs"))
        self.assertNotContains(response, "Copying")
        self.assertContains(response, "x" * 200)

    def test_single_search_and_reset_for_legacy_links(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("operations:jobs"), {"state": "queued", "kind": "test.noop"})
        self.assertContains(response, 'type="search" name="q"', count=1)
        self.assertNotContains(response, '<select')
        self.assertContains(response, 'No-op')
        self.assertContains(response, f'href="{reverse("operations:jobs")}"')
        self.assertNotContains(response, 'class="pagination')

    def test_the_worker_warning_shows_when_a_visible_job_waits_for_a_stale_worker(self):
        # the panel uses the same rule (job_panel.test.js)
        stale = django_timezone.now() - timedelta(minutes=2)
        WorkerLease.objects.create(name="worker", holder="h:1:a", host="h", heartbeat_at=stale)
        self.client.force_login(self.user)
        for state, warned in ((Operation.QUEUED, True), (Operation.RUNNING, True), (Operation.CANCELLING, True),
                              (Operation.UNCERTAIN, False), (Operation.SUCCEEDED, False)):
            Operation.objects.filter(pk=self.op.pk).update(state=state, worker="" if state == Operation.QUEUED else "h:1:a")
            response = self.client.get(reverse("operations:jobs"))
            (self.assertContains if warned else self.assertNotContains)(response, "The job worker", msg_prefix=state)
        # a job a request runs does not wait for the worker
        for state in (Operation.RUNNING, Operation.CANCELLING):
            Operation.objects.filter(pk=self.op.pk).update(state=state, worker=Operation.REQUEST)
            self.assertNotContains(self.client.get(reverse("operations:jobs")), "Worker unavailable", msg_prefix=state)
        Operation.objects.filter(pk=self.op.pk).update(state=Operation.RUNNING, worker="h:1:a")
        WorkerLease.objects.update(heartbeat_at=django_timezone.now())
        self.assertNotContains(self.client.get(reverse("operations:jobs")), "Worker unavailable")
        # another user's running job is not this user's concern
        other = get_user_model().objects.create_user("page_other2", "o2@example.com", "pw")
        WorkerLease.objects.update(heartbeat_at=stale)
        self.client.force_login(other)
        self.assertNotContains(self.client.get(reverse("operations:jobs")), "Worker unavailable")

    def test_an_uncertain_state_has_the_warning_s_dot(self):
        Operation.objects.filter(pk=self.op.pk).update(state=Operation.UNCERTAIN)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse("operations:jobs")),
                            '<span class="vm-state vm-state-warning"><span class="job-state">uncertain</span></span>')

    def test_a_narrow_list_shows_resource_and_user_under_the_job(self):
        Operation.objects.filter(pk=self.op.pk).update(resource_label="molnheim-test-host/molnheim-test-vm")
        self.client.force_login(self.admin)
        html = self.client.get(reverse("operations:jobs")).content.decode()
        # below md only Job and State are columns
        for header in ("Resource", "User"):
            self.assertRegex(html, rf'<th scope="col" class="text-nowrap d-none d-md-table-cell">\s*<a [^>]+>{header} ')
        self.assertRegex(html, r'<div class="d-md-none small text-body-secondary">.* · page_user</div>')
        narrow = re.search(r'<div class="d-md-none small">(.*?)</div>', html, re.S).group(1)
        self.assertIn('<span class="text-nowrap">molnheim-test-vm</span>', narrow)
        # a plain user's list has no user
        self.client.force_login(self.user)
        self.assertNotContains(self.client.get(reverse("operations:jobs")), "· page_user</div>")

    def test_the_list_shows_an_active_jobs_progress(self):
        Operation.objects.filter(pk=self.op.pk).update(state=Operation.RUNNING, progress_done=3, progress_total=10)
        self.client.force_login(self.user)
        response = self.client.get(reverse("operations:jobs"))
        self.assertContains(response, "3 / 10")
        self.assertContains(response, 'aria-valuenow="30"')
        Operation.objects.filter(pk=self.op.pk).update(state=Operation.SUCCEEDED)
        self.assertNotContains(self.client.get(reverse("operations:jobs")), 'role="progressbar"')

    def test_states_and_phases_show_translated(self):
        Operation.objects.filter(pk=self.op.pk).update(state=Operation.RUNNING, phase="Merging the snapshot")
        self.client.force_login(self.admin)
        fake = lambda *args: f"T[{args[-1]}]"  # noqa: E731
        with patch.object(translation._trans, "gettext", side_effect=fake), \
                patch.object(translation._trans, "pgettext", side_effect=fake):
            listed = self.client.get(reverse("operations:jobs"))
            detail = self.client.get(reverse("operations:job", args=[self.op.pk]))
        for response in (listed, detail):
            self.assertContains(response, '<span class="vm-state vm-state-primary"><span class="job-state">T[running]</span></span>')
            self.assertContains(response, "T[Merging the snapshot]")
        self.assertContains(listed, 'T[Search all job columns]')

    def test_the_detail_shows_progress_in_bytes_for_kinds_that_count_bytes(self):
        Operation.objects.filter(pk=self.op.pk).update(progress_done=3 * 1024 ** 3, progress_total=6 * 1024 ** 3)
        self.client.force_login(self.admin)
        url = reverse("operations:job", args=[self.op.pk])
        response = self.client.get(url)
        self.assertContains(response, 'aria-valuenow="50"')
        self.assertContains(response, str(3 * 1024 ** 3))
        with patch.object(fakes.NoopKind, "progress_bytes", True):
            self.assertContains(self.client.get(url), "3\xa0GiB / 6\xa0GiB")
