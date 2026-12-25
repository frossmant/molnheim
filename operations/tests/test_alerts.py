# Modified for Molnheim.
"""Alerts: a failed backup, a scheduled backup not taken, backups found missing and an uncertain job are
queued with the change they tell of and sent by mail and webhook; /healthz tells a monitor whether the
worker runs."""

import json
from datetime import time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from operations import alerts, events, jobs
from operations.models import Alert, Delivery, NotifyTarget, Operation, WorkerLease
from operations.utils import say, words


def target(kind="email", name="", **values):
    config = {"email": {"to": "ops@example.com", "prefix": "Molnheim:"}, "webhook": {"url": "https://hooks.example.com/x"},
              "syslog": {"host": "127.0.0.1", "port": 514}}[kind]
    return NotifyTarget.objects.create(**{"name": name or kind, "kind": kind, "config": config, "events": list(events.EVENTS), "repeat": 0, **values})


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class AlertTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser("al_admin", "al@example.com", "pw")

    def op(self, kind, **values):
        return Operation.objects.create(**{**dict(
            kind=kind, user=self.user, username="al_admin", state=Operation.RUNNING, submission_key=f"key-{Operation.objects.count():012d}",
            resource="backup:x", resource_label="vm1 2026-11-19 03:00", params={}, intent={}), **values})

    def subjects(self):
        return [words(row.subject) for row in Alert.objects.order_by("pk")]

    def test_none_queued_while_no_target_wants_it(self):
        alerts.alert(say("Subject"), say("Text"))
        target(enabled=False)
        target(name="other", events=["vm.created"])
        alerts.alert(say("Subject"), say("Text"), event="vm.deleted")
        self.assertFalse(Alert.objects.exists())

    def test_the_ends_of_jobs_are_events(self):
        target()
        jobs.finish(self.op("backup.create"), jobs.Outcome(Operation.FAILED, error=say("Disk full")))
        jobs.finish(self.op("volume.clone"), jobs.Outcome(Operation.FAILED, error=say("Refused")))
        jobs.finish(self.op("instance.clone"), jobs.Outcome(Operation.UNCERTAIN, error=say("Host gone")))
        jobs.finish(self.op("backup.create"), jobs.Outcome(Operation.CANCELLED))
        jobs.finish(self.op("volume.clone"), jobs.Outcome(Operation.SUCCEEDED))  # of no event
        jobs.finish(self.op("panel.maintenance"), jobs.Outcome(Operation.FAILED, error=say("mail down")))  # it would feed itself
        self.assertEqual(list(Alert.objects.order_by("pk").values_list("event", "level")),
                         [("backup.failed", "critical"), ("job.failed", "warning"), ("job.uncertain", "critical")])
        alerts.send()
        self.assertEqual([m.subject for m in mail.outbox][0], "Molnheim: Job failed: Back up virtual machine: vm1 2026-11-19 03:00")
        self.assertEqual(mail.outbox[2].subject, "Molnheim: Job ended uncertain: Clone VM: vm1 2026-11-19 03:00")
        self.assertIn("Disk full", mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].to, ["ops@example.com"])
        self.assertFalse(Delivery.objects.filter(sent_at=None).exists())

    def test_a_target_is_told_in_its_language(self):
        target(language="tr")
        jobs.finish(self.op("backup.create"), jobs.Outcome(Operation.FAILED, error=say("Disk full")))
        alerts.send()
        self.assertEqual(mail.outbox[0].subject, "Molnheim: İş başarısız: Sanal makineyi yedekle: vm1 2026-11-19 03:00")

    def test_vms_made_moved_and_deleted_are_told_with_who_did_it(self):
        from computes.models import Compute
        from instances.models import Instance

        one, two = (Compute.objects.create(name=name, hostname=f"192.0.2.{n}", type=1) for n, name in enumerate(("srv1", "srv2"), 1))
        vm = Instance.objects.create(compute=two, name="web1", uuid="77777777-0000-4000-8000-000000000001")
        target(address="https://panel.example.com")
        about = {"resource": f"instance:{vm.uuid}", "resource_label": "srv1/web1"}
        jobs.finish(self.op("instance.migrate", **about, params={"target": two.pk}, intent={"compute": one.pk, "uuid": vm.uuid}), jobs.Outcome(Operation.SUCCEEDED))
        self.assertEqual(words(Alert.objects.get().text), "web1 moved from srv1 to srv2.")
        vm.delete()
        op = self.op("instance.delete", **about, intent={"compute": one.pk, "uuid": vm.uuid})
        jobs.finish(op, jobs.Outcome(Operation.SUCCEEDED))
        row = Alert.objects.get(event="vm.deleted")
        self.assertEqual((row.vm, row.host, row.username, row.path), ("web1", "srv1", "al_admin", f"/jobs/{op.pk}/"))
        alerts.send()
        self.assertEqual(mail.outbox[1].subject, "Molnheim: VM deleted: web1")
        self.assertIn(f"https://panel.example.com/jobs/{op.pk}/", mail.outbox[1].body)

    def test_changes_in_the_panel_are_events_of_what_they_change(self):
        for resource, action, event in (("instance:u", "power on", "vm.started"), ("instance:u", "force off", "vm.stopped"), ("instance:u", "edit options", "vm.changed"),
                                        ("instance:u", "download console file", None), ("instance:u", "tuning ack CPU", None), ("compute:1", "add", "host.changed"),
                                        ("panel:settings", "change", "panel.changed")):
            with self.subTest(action=action):
                self.assertEqual(events.of_change(resource, action), event)
        target()
        jobs.finish(self.op("panel.change", resource="panel:settings", resource_label="Settings", params={"action": "change x"}),
                    jobs.Outcome(Operation.FAILED, error=say("no")))
        self.assertFalse(Alert.objects.exists())  # the user was shown it

    def test_every_event_is_whole(self):
        numbers = [event.number for event in events.EVENTS.values()]
        self.assertEqual(len(numbers), len(set(numbers)))
        for chosen in (*events.DONE.values(), *events.FAILED.values(), *events.FORMER, *events.USUAL):
            self.assertIn(chosen, events.EVENTS)

    def test_a_plain_text_error_or_a_failing_queue_never_stops_a_job_ending(self):
        target()
        jobs.finish(self.op("instance.clone"), jobs.Outcome(Operation.UNCERTAIN, error=["plain words"]))
        op = self.op("backup.create")
        with patch("operations.alerts.Alert.save", side_effect=RuntimeError("queue broke")), self.assertLogs("operations.alerts"):
            jobs.finish(op, jobs.Outcome(Operation.FAILED, error=say("Disk full")))
        op.refresh_from_db()
        self.assertEqual(op.state, Operation.FAILED)
        alerts.send()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("plain words", mail.outbox[0].body)

    def test_one_target_down_holds_up_none_of_the_others(self):
        target()
        target("webhook")
        for _ in range(3):
            alerts.alert(say("Subject"), say("Text"))
        with patch("operations.notify.post", side_effect=OSError("refused")) as post:
            self.assertEqual(alerts.send(), {"webhook"})
        self.assertEqual((post.call_count, len(mail.outbox)), (1, 3))  # one timeout a pass, not one a notice
        waiting = Delivery.objects.filter(target__name="webhook")
        self.assertEqual(sorted(waiting.values_list("tries", "error")), [(0, ""), (0, ""), (1, "refused")])
        with patch("operations.notify.post") as post:
            self.assertEqual(alerts.send(), set())
        self.assertEqual((post.call_count, len(mail.outbox)), (3, 3))  # not mailed twice
        self.assertEqual(json.loads(post.call_args.args[1])["subject"], "Subject")

    def test_a_try_another_worker_claimed_is_not_sent_again(self):
        target()
        alerts.alert(say("Subject"), say("Text"))
        real = Delivery.objects.filter

        def taken_meanwhile(*args, **kwargs):
            if "tries" in kwargs:  # the claim: another worker's came first
                real().update(tries=1)
            return real(*args, **kwargs)

        with patch.object(Delivery.objects, "filter", side_effect=taken_meanwhile):
            alerts.send()
        self.assertEqual(mail.outbox, [])

    def test_the_same_is_not_told_again_within_the_time_a_target_names(self):
        from computes.models import Compute

        host, other = (Compute.objects.create(name=name, hostname=name, type=1) for name in ("a", "b"))
        target(repeat=15)
        target(name="each", repeat=0)
        for compute in (host, host, other):
            alerts.alert(say("Full"), say("Text"), event="host.usage", compute=compute)
        alerts.alert(say("Full"), say("Text"), event="host.usage", compute=host, resolved=True)
        self.assertEqual([Delivery.objects.filter(target__name=name).count() for name in ("email", "each")], [3, 4])
        Alert.objects.update(created_at=timezone.now() - timedelta(minutes=16))
        alerts.alert(say("Full"), say("Text"), event="host.usage", compute=host)
        self.assertEqual(Delivery.objects.filter(target__name="email").count(), 4)
        alerts.alert(say("One"), say("Text"), event="panel.certificate")  # of no host: by what it says
        alerts.alert(say("Two"), say("Text"), event="panel.certificate")
        self.assertEqual(Delivery.objects.filter(target__name="email").count(), 6)

    def test_a_target_hears_of_its_clusters_and_tags_only(self):
        from computes.models import Cluster, Compute, Tag
        from instances.models import Instance

        host = Compute.objects.create(name="a", hostname="a", type=1, customer="acme", cluster="one")
        far = Compute.objects.create(name="b", hostname="b", type=1, customer="acme", cluster="two")
        cluster = Cluster.objects.filter(customer="acme", name="one").first() or Cluster.objects.create(customer="acme", datacenter=host.site_name, name="one")
        target(name="cluster").clusters.add(cluster)
        target(name="tag", tags=["prod"])
        target(name="over", recoveries=False)
        vm = Instance.objects.create(compute=host, name="v", uuid="77777777-0000-4000-8000-000000000002")

        def told(**about):
            Alert.objects.all().delete()
            alerts.alert(say("Subject"), say("Text"), event="vm.fault", **about)
            return sorted(Delivery.objects.values_list("target__name", flat=True))
        self.assertEqual(told(vm=vm), ["cluster", "over"])
        vm.tags.add(Tag.objects.create(name="prod"))
        self.assertEqual(told(vm=vm), ["cluster", "over", "tag"])
        self.assertEqual(told(compute=far), ["over", "tag"])
        self.assertEqual(told(vm_name="gone"), ["over", "tag"])
        self.assertEqual(told(vm=vm, resolved=True), ["cluster", "tag"])

    def test_a_notice_is_given_up_after_its_tries_and_sent_again_when_asked(self):
        target("webhook", events=["job.failed"])
        alerts.alert(say("Subject"), say("Text"))
        with patch("operations.notify.post", side_effect=OSError("refused")) as post, self.assertLogs("operations.alerts", "ERROR"):
            for _ in range(alerts.TRIES + 2):
                alerts.send()
        self.assertEqual(post.call_count, alerts.TRIES)
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse("notify:sent"), {"delivery": "failed"}), "refused")
        self.client.post(reverse("notify:sent"), {"id": Delivery.objects.get().pk, "action": "retry"})
        with patch("operations.notify.post") as post:
            alerts.send()
        post.assert_called_once()
        self.assertContains(self.client.get(reverse("notify:sent")), "Subject")
        self.assertEqual(self.client.post(reverse("notify:sent"), {"id": "x", "action": "retry"}).status_code, 400)
        Alert.objects.update(created_at=timezone.now() - alerts.KEPT - timedelta(minutes=1))
        alerts.send()
        self.assertFalse(Alert.objects.exists())

    @override_settings(TIME_ZONE="UTC")
    def test_quiet_hours_hold_all_but_the_critical_and_end_in_one_message(self):
        night = timezone.now().replace(hour=23, minute=0, second=0, microsecond=0)
        people, machine = target(quiet_from=time(22), quiet_to=time(7)), target("webhook", quiet_from=time(22), quiet_to=time(7))
        with patch("django.utils.timezone.now", return_value=night), patch("operations.notify.post") as post:
            alerts.alert(say("Created"), say("One"), event="vm.created")
            alerts.alert(say("Usage"), say("Two"), event="host.usage")
            alerts.alert(say("Down"), say("Three"), event="host.offline")
            alerts.alert(say("Down"), say("Up again"), event="host.offline", resolved=True)
            alerts.send()
            self.assertEqual([m.subject for m in mail.outbox], ["Molnheim: Down"])
            self.assertEqual(post.call_count, 1)
        with patch("django.utils.timezone.now", return_value=night + timedelta(hours=9)), patch("operations.notify.post") as post:
            alerts.alert(say("Morning"), say("Four"), event="vm.created")
            self.assertEqual(alerts.send(), set())
            self.assertEqual([m.subject for m in mail.outbox[1:]], ["Molnheim: 3 notifications of the quiet hours", "Molnheim: Morning"])
            self.assertIn("23:00 Created\n23:00 Usage\n23:00 Over: Down", mail.outbox[1].body)
            self.assertEqual(post.call_count, 4)  # a program gets each
            alerts.send()
            self.assertEqual(post.call_count, 4)
        self.assertFalse(Delivery.objects.filter(sent_at=None).exists())
        self.assertFalse(people.quiet_at(night.replace(hour=12)) or machine.quiet_at(night.replace(hour=7)))

    @override_settings(TIME_ZONE="UTC")
    def test_a_refused_message_of_the_quiet_hours_is_tried_again_whole(self):
        night = timezone.now().replace(hour=23, minute=0, second=0, microsecond=0)
        target(quiet_from=time(22), quiet_to=time(7))
        with patch("django.utils.timezone.now", return_value=night):
            alerts.alert(say("Created"), say("One"), event="vm.created")
            alerts.alert(say("Usage"), say("Two"), event="host.usage")
        with patch("django.utils.timezone.now", return_value=night + timedelta(hours=9)):
            with patch("operations.notify.send", side_effect=OSError("down")):
                self.assertEqual(alerts.send(), {"email"})
            self.assertEqual(set(Delivery.objects.values_list("tries", "error")), {(1, "down")})
            alerts.send()
        self.assertEqual([m.subject for m in mail.outbox], ["Molnheim: 2 notifications of the quiet hours"])

    def test_signing_in_is_an_event(self):
        target()
        self.client.force_login(self.user)
        self.assertEqual(self.subjects(), ["User signed in: al_admin"])


class HealthzTests(TestCase):
    def test_without_a_login_it_tells_whether_the_worker_runs(self):
        response = self.client.get(reverse("healthz"))
        from molnheim.build_info import VERSION, REVISION
        self.assertEqual((response.json()["version"], response.json()["commit"]), (VERSION, REVISION))
        self.assertEqual((response.status_code, response.json()["worker"]), (503, False))
        WorkerLease.objects.create(holder="w", host="h", heartbeat_at=timezone.now())
        response = self.client.get(reverse("healthz"))
        self.assertEqual((response.status_code, response.json()["worker"], response.json()["database"]), (200, True, True))
        WorkerLease.objects.update(heartbeat_at=timezone.now() - timedelta(minutes=5))
        self.assertEqual(self.client.get(reverse("healthz")).status_code, 503)
        from django.db import InterfaceError
        with patch("operations.views.last_seen", side_effect=InterfaceError("connection already closed")):
            response = self.client.get(reverse("healthz"))
        self.assertEqual((response.status_code, response.json()["database"]), (503, False))
        self.assertIn("no-store", response["Cache-Control"])
