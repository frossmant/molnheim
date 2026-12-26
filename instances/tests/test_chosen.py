import json
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from computes import apart, cover, focus, plan_mail
from computes.models import ApartRule, Cluster, Compute, RestartRule, Tag
from instances import chosen, setup
from instances.models import Instance, PowerSchedule, SnapshotPolicy
from instances.schedules import following, run_schedules
from instances.views import _order_links
from operations.claims import Busy
from operations.utils import say
from power.models import StartOrder
from vmbackups import schedule
from vmbackups.models import Backup, BackupPolicy, BackupRun, BackupTarget


class ChosenTests(TestCase):
    """Which VMs a schedule is for, and what the pages tell of it."""

    def setUp(self):
        self.boss = User.objects.create_superuser("boss", "b@example.com", "pw")
        self.client.force_login(self.boss)
        self.host = Compute.objects.create(name="h1", hostname="h1", login="root", datacenter="S", customer="C", cluster="lab", type=2)
        self.cluster = Cluster.of(self.host)
        self.scope = "?site=S&customer=C&cluster=lab"
        self.web, self.db, self.other = (Instance.objects.create(compute=self.host, name=name, uuid=name, vm_group=group) for name, group in (
            ("web", "Shop"), ("db", "Shop / Data"), ("other", "Shopping")))
        self.shop = [[self.cluster.pk, "Shop"]]
        self.target = BackupTarget.objects.create(name="nas")

    def names(self, vms):
        return sorted(vm.name for vm in vms)

    def policy(self, **fields):
        return BackupPolicy.objects.create(name="Nightly", target=self.target, time=time(1), keep=3, owner=self.boss, **fields)

    def test_a_vm_group_brings_those_inside_it_and_later_ones(self):
        policy = self.policy(vm_groups=self.shop)
        self.assertEqual(self.names(policy.vms()), ["db", "web"])
        Instance.objects.filter(pk=self.other.pk).update(vm_group="Shop / Data / New")
        self.assertEqual(self.names(policy.vms()), ["db", "other", "web"])
        self.assertEqual(chosen.covering(BackupPolicy, Instance.objects.get(pk=self.other.pk)), [policy])
        self.assertIn("Shop", self.client.get(reverse("vmbackups:policies")).content.decode())

    def test_all_forms_offer_the_same(self):
        value = json.dumps(self.shop[0])
        page = self.client.get(reverse("instances:snapshot_schedule_new"))
        self.assertContains(page, f"{self.cluster.name} · Shop / Data")
        data = {"name": "S", "scope": "group", "vm_groups": [value], "instances": [self.other.pk], "time": "02:00", "weekdays": ["0"], "keep": 2, "enabled": "on"}
        self.client.post(reverse("instances:snapshot_schedule_new"), data)
        made = SnapshotPolicy.objects.get()
        self.assertEqual((made.vm_groups, self.names(made.vms()), made.instances.count()), (self.shop, ["db", "web"], 0))
        self.client.post(reverse("instances:snapshot_schedule", args=[made.pk]), {**data, "scope": "compute", "compute": self.host.pk})
        made.refresh_from_db()
        self.assertEqual((made.vm_groups, self.names(made.vms())), ([], ["db", "other", "web"]))
        self.client.post(reverse("instances:snapshot_schedule_new"), {**data, "name": "None", "vm_groups": []})
        self.assertEqual(SnapshotPolicy.objects.count(), 1)

    def test_a_group_that_is_used_follows_its_new_name_and_is_not_removed(self):
        policy = self.policy(vm_groups=[[self.cluster.pk, "Shop / Data"], [self.cluster.pk + 1, "Shop"]])
        self.assertEqual(chosen.users_of(self.cluster, "Shop"), ["Nightly"])
        self.assertEqual(chosen.users_of(self.cluster, "Shopping"), [])
        chosen.rename(self.cluster, "Shop", "Store")
        policy.refresh_from_db()
        self.assertEqual(policy.vm_groups, [[self.cluster.pk, "Store / Data"], [self.cluster.pk + 1, "Shop"]])

    def test_the_start_order_is_at_the_cluster(self):
        page = self.client.get(reverse("start_order") + self.scope)
        self.assertContains(page, "add-vms")
        self.assertNotContains(self.client.get(reverse("availability") + self.scope), "add-vms")
        back = self.client.post(reverse("power:order"), {"cluster": self.cluster.pk, "vm": [self.web.pk]})
        self.assertRedirects(back, reverse("start_order") + self.scope, fetch_redirect_response=False)
        self.assertContains(self.client.get(reverse("start_order") + self.scope), f"place-{StartOrder.objects.get().pk}")
        self.assertContains(self.client.get(reverse("power:index")), "1 VM with a number")

    def test_protection(self):
        self.policy(vm_groups=self.shop)
        StartOrder.objects.create(instance=self.web, place=4)
        vms = {vm.name: vm for vm in cover.rows(list(Instance.objects.select_related("compute")), self.cluster)}
        self.assertEqual([vms["web"].cover[key][0] for key in ("backup", "snapshots", "redundancy", "order")], ["look", "none", "none", "good"])
        self.assertEqual((vms["other"].cover["backup"][0], vms["other"].gaps), ("bad", ["backup"]))
        page = self.client.get(reverse("protection") + self.scope + "&show=order")
        self.assertEqual(self.names(vm for vm, _parts in page.context["rows"]), ["db", "other"])
        self.assertContains(self.client.get(reverse("instances:protection", args=[self.web.pk])), "Number 4")

    def test_what_a_choice_is_now(self):
        url = reverse("instances:chosen_vms")
        tag = Tag.objects.create(name="prod")
        self.web.tags.add(tag)
        for query, text in (({"scope": "group", "vm_groups": json.dumps(self.shop[0])}, "2 VMs now: db, web"), ({"scope": "tag", "tag": tag.pk}, "1 VM now: web"),
                            ({"scope": "compute", "compute": self.host.pk}, "3 VMs now: db, other, web"), ({"scope": "group", "vm_groups": "[1"}, ""),
                            ({"scope": "tag", "tag": "x"}, ""), ({"scope": "tag", "tag": 999}, "No VM now."), ({}, "")):
            with self.subTest(query=query):
                self.assertEqual(self.client.get(url, query).json(), {"text": text, "twice": []})
        self.client.force_login(User.objects.create_user("u"))
        self.assertNotEqual(self.client.get(url).status_code, 200)

    def test_several_vms_are_added_from_the_protection_page(self):
        policy = self.policy()
        self.policy_of_group = BackupPolicy.objects.create(name="All", target=self.target, time=time(1), keep=3, vm_groups=self.shop)
        url = lambda kind: reverse("cover_add", args=[self.cluster.pk, kind])
        both = [self.web.pk, self.db.pk]
        page = self.client.get(url("backup"), {"vm": both})
        self.assertEqual([row.name for row in page.context["policies"]], ["Nightly"])
        self.assertContains(self.client.post(url("backup"), {"vm": both, "schedule": policy.pk}), "has no storage pool on h1")
        self.assertContains(self.client.post(url("backup"), {"vm": both, "schedule": self.policy_of_group.pk}), "Choose a schedule.")
        self.assertRedirects(self.client.post(url("backup"), {"vm": both, "schedule": "new"}), reverse("vmbackups:policy_new") + f"?vm={self.db.pk}&vm={self.web.pk}")
        made = SnapshotPolicy.objects.create(name="S", time=time(2))
        self.assertRedirects(self.client.post(url("snapshots"), {"vm": both, "schedule": made.pk}), reverse("protection") + self.scope)
        self.assertEqual((self.names(made.vms()), SnapshotPolicy.objects.get().owner), (["db", "web"], self.boss))
        StartOrder.objects.create(instance=self.web, place=4)
        self.client.post(url("order"), {"vm": [*both, self.other.pk]})
        self.assertEqual(dict(StartOrder.objects.values_list("instance__name", "place")), {"web": 4, "db": 5, "other": 6})
        for wrong in (url("backup"), url("x") + f"?vm={self.web.pk}", url("order") + "?vm=999"):
            self.assertEqual(self.client.get(wrong).status_code, 404, wrong)
        self.assertContains(self.client.get(reverse("instances:protection", args=[self.other.pk])), reverse("vmbackups:policy_new") + f"?vm={self.other.pk}")

    def test_a_schedule_tells_of_vms_that_have_one(self):
        first, url = self.policy(vm_groups=self.shop), reverse("instances:chosen_vms")
        both = {"scope": "instances", "instances": [self.web.pk, self.other.pk], "kind": "backup"}
        self.assertEqual(self.client.get(url, both).json(), {"text": "", "twice": ["web is already in Nightly, at 01:00."]})
        self.assertEqual(self.client.get(url, {**both, "policy": first.pk}).json()["twice"], [])
        self.assertEqual(self.client.get(url, {**both, "kind": "snapshot"}).json()["twice"], [])
        BackupPolicy.objects.update(enabled=False)
        self.assertEqual(self.client.get(url, both).json()["twice"], [])

    def test_the_lists_tell_how_many_vms_they_are_for(self):
        policy = self.policy(vm_groups=self.shop)
        self.assertContains(self.client.get(reverse("vmbackups:policies")), "2 VMs now")
        Instance.objects.update(vm_group="")
        self.assertContains(self.client.get(reverse("vmbackups:policies")), "No VM now: it does nothing")
        SnapshotPolicy.objects.create(name="S", time=time(2), vm_groups=policy.vm_groups)
        self.assertContains(self.client.get(reverse("instances:snapshot_schedules")), "No VM now: it does nothing")

    def test_a_new_vm_is_told_how_it_is_backed_up(self):
        single, group = self.policy(), BackupPolicy.objects.create(name="Shops", target=self.target, time=time(3), keep=3, vm_groups=self.shop)
        def choice(name):
            return setup.backups(self.host, name)
        with patch.object(BackupTarget, "pool_on", return_value="pool"):
            self.assertEqual([row.name for row, _whom in choice("Shop / Data")["covered"]], ["Shops"])
            self.assertEqual((choice("Mail")["covered"], [row.name for row in choice("Mail")["offered"]]), ([], ["Nightly"]))
        for key in (single.pk, group.pk, "", None, "x", 999):
            setup.give(self.other, {"backup_policy": key})
        self.assertEqual((list(single.instances.all()), group.instances.count()), ([self.other], 0))

    def test_a_schedule_only_on_some_days(self):
        zone = ZoneInfo("UTC")
        with patch("vmbackups.schedule.timezone.get_default_timezone", return_value=zone):
            policy = self.policy(vm_groups=self.shop, weekdays="6")  # Sundays
            BackupPolicy.objects.update(created_at=datetime(2026, 1, 1, tzinfo=zone))
            policy.refresh_from_db()
            wednesday = datetime(2026, 12, 23, 12, tzinfo=zone)
            self.assertEqual((schedule.upcoming(policy, wednesday), schedule.last_closed(policy, wednesday)),
                             (datetime(2026, 12, 27, 1, tzinfo=zone), datetime(2026, 12, 20, 1, tzinfo=zone)))
            self.assertEqual(list(schedule.occurrences(policy, datetime(2026, 12, 23, 2, tzinfo=zone))), [])
            self.assertEqual(len(list(schedule.occurrences(policy, datetime(2026, 12, 27, 2, tzinfo=zone)))), 1)
        self.assertContains(self.client.get(reverse("vmbackups:policies")), "Sunday")
        both = {"scope": "instances", "instances": [self.web.pk], "kind": "backup"}  # on other days it is not twice
        url = reverse("instances:chosen_vms")
        self.assertEqual((self.client.get(url, {**both, "weekdays": ["0", "1"]}).json()["twice"], len(self.client.get(url, {**both, "weekdays": ["6"]}).json()["twice"])), ([], 1))

    def test_a_rule_for_a_vm_group(self):
        with patch("computes.focus.ask_again"):
            self.client.post(reverse("restart_rule", args=[self.cluster.pk]), {"scope": "group", "vm_groups": [json.dumps(self.shop[0])], "restart": "on"})
            self.client.post(reverse("keep_apart", args=[self.cluster.pk]), {"name": "Shops apart", "kind": "hosts", "scope": "group", "vm_groups": [json.dumps(self.shop[0])]})
        self.cluster.redundancy = [{"id": "g", "name": "Main", "mode": "pool", "sides": [{"hosts": [self.host.pk]}], "everyone": False}]
        self.cluster.save()
        answers = focus.answers([self.host], self.cluster)
        self.assertEqual([answers[vm.pk].on for vm in (self.web, self.db, self.other)], [True, True, False])
        rule = ApartRule.objects.get()
        self.assertEqual((rule.vm_groups, self.names(rule.instances.all())), (self.shop, ["db", "web"]))
        Instance.objects.filter(pk=self.other.pk).update(vm_group="Shop / New")  # follows by itself
        apart.sync()
        self.assertEqual(self.names(rule.instances.all()), ["db", "other", "web"])
        chosen.rename(self.cluster, "Shop", "Store")
        self.assertEqual((RestartRule.objects.get().vm_groups, ApartRule.objects.get().vm_groups), ([[self.cluster.pk, "Store"]],) * 2)
        self.assertContains(self.client.get(reverse("availability") + self.scope), "VM groups: Store")

    def test_why_a_vm_is_not_protected(self):
        policy = self.policy(vm_groups=self.shop)
        run = BackupRun.objects.create(policy=policy, instance=self.web, day=date(2026, 12, 20), state=BackupRun.FAILED, note=say("The pool is full"))
        vms = {vm.name: vm for vm in cover.rows(list(Instance.objects.select_related("compute")), self.cluster)}
        self.assertIn("Nightly, 2026-12-20: Failed. The pool is full", vms["web"].why["backup"][0])
        self.assertEqual(vms["web"].why["backup"][1][-1][1], "Nightly")
        self.assertEqual(vms["other"].why["redundancy"][0], ["Its host is in no redundancy group."])
        page = self.client.get(reverse("protection") + self.scope)
        self.assertContains(page, reverse("instances:protection", args=[self.web.pk]))  # why is told at the side
        self.assertContains(self.client.get(reverse("instances:protection", args=[self.web.pk])), "The pool is full")
        run.delete()
        self.cluster.redundancy = [{"id": "g", "name": "Main", "mode": "pool", "sides": [{"hosts": [self.host.pk]}], "everyone": False}]
        self.cluster.save()
        Instance.objects.filter(pk=self.db.pk).update(remote_restart=False)
        vms = {vm.name: vm for vm in cover.rows(list(Instance.objects.select_related("compute")), self.cluster)}
        self.assertEqual((vms["db"].why["redundancy"][0], vms["web"].why["redundancy"][0]),
                         (["It is turned off in its settings."], ["The group Main is only for the VMs that are added to it."]))

    def test_what_a_template_gives(self):
        policy, tag = self.policy(), Tag.objects.create(name="prod")
        tagged = BackupPolicy.objects.create(name="Prod", target=self.target, time=time(3), keep=3, tag=tag)
        Instance.objects.filter(pk=self.other.pk).update(is_template=True)
        self.other.refresh_from_db()
        self.client.post(reverse("instances:set_defaults", args=[self.other.pk]), {"vm_group": "Shop / Data", "default-tags": ["Prod", "new one"], "backup_policy": policy.pk, "redundant": "no"})
        self.assertEqual(setup.defaults(self.other), {"vm_group": "Shop / Data", "backup_policy": policy.pk, "redundant": "no"})  # a name that is no tag: none is kept
        self.client.post(reverse("instances:set_defaults", args=[self.other.pk]), {"vm_group": "Shop / Data", "default-tags": ["Prod"], "backup_policy": policy.pk})
        self.assertEqual(setup.defaults(self.other)["tags"], ["prod"])
        self.assertEqual(self.client.post(reverse("instances:set_defaults", args=[self.web.pk])).status_code, 404)
        with patch.object(BackupTarget, "pool_on", return_value="pool"):
            shown = setup.backups(self.host, "Shop / Data", ["prod"])
            page = self.client.get(reverse("instances:backups_of", args=[self.host.pk]), {"tags": ["prod"]})
        self.assertEqual([row.name for row, _whom in shown["covered"]], [tagged.name])
        self.assertContains(page, "Backed up by Prod")
        setup.give(self.web, {"vm_tags": "prod,web", "backup_policy": str(policy.pk)})  # Prod has it by itself: not in the other too
        setup.give(self.db, {"vm_tags": "web", "backup_policy": str(policy.pk)})
        self.assertEqual((sorted(self.web.tags.values_list("name", flat=True)), self.names(policy.instances.all())), (["prod", "web"], ["db"]))
        BackupPolicy.objects.create(name="Shops", target=self.target, time=time(4), keep=3, vm_groups=self.shop)
        self.assertIn("Prod and Shops both", setup.backups(self.host, "Shop", ["prod"])["twice"])
        BackupPolicy.objects.filter(name="Shops").update(weekdays="6")
        BackupPolicy.objects.filter(name="Prod").update(weekdays="01")
        self.assertEqual(setup.backups(self.host, "Shop", ["prod"])["twice"], "")

    def test_a_template_gives_a_number_and_checks(self):
        Instance.objects.filter(pk=self.other.pk).update(is_template=True)
        self.other.refresh_from_db()
        url = reverse("instances:set_defaults", args=[self.other.pk])
        self.client.post(url, {"checks": "nonsense"})
        self.assertEqual(setup.defaults(self.other), {})
        self.client.post(url, {"place": "next", "checks": "https://{name}.example.com/\n{name}.example.com:22"})
        StartOrder.objects.create(instance=self.db, place=4)
        setup.give_more(self.web, setup.defaults(self.other))
        self.assertEqual(StartOrder.objects.get(instance=self.web).place, 5)
        self.assertEqual(sorted(self.web.service_checks.values_list("kind", "url", "host", "port")), [("http", "https://web.example.com/", "", None), ("tcp", "", "web.example.com", 22)])
        self.assertEqual(setup.more(setup.defaults(self.other)), ["the next start number", "2 service checks"])

    def test_rules_are_changed_and_ordered(self):
        tag, url = Tag.objects.create(name="prod"), reverse("restart_rule", args=[self.cluster.pk])
        self.web.tags.add(tag)
        first = {"scope": "group", "vm_groups": [json.dumps(self.shop[0])], "restart": "on"}
        self.client.post(url, first)
        self.client.post(url, {"scope": "tag", "tag": tag.pk, "restart": "off"})
        group, by_tag = self.cluster.restart_rules.all()
        self.assertContains(self.client.get(reverse("availability") + self.scope), "web: the rule for Shop comes first and decides.")
        page = self.client.get(url, {"rule": by_tag.pk})
        self.assertContains(page, f'<option value="{tag.pk}" selected>prod</option>', html=True)
        self.client.post(url, {"rule": by_tag.pk, **first})  # there is one for that already
        self.assertEqual(self.cluster.restart_rules.get(pk=by_tag.pk).tag, tag)
        self.client.post(url, {"rule": by_tag.pk, "scope": "tag", "tag": tag.pk, "restart": "off", "pinned": "on"})
        self.assertTrue(self.cluster.restart_rules.get(pk=by_tag.pk).pinned)
        self.client.post(url, {"move": f"up-{by_tag.pk}"})
        self.assertEqual(list(self.cluster.restart_rules.values_list("pk", flat=True)), [by_tag.pk, group.pk])
        self.client.post(url, {"order": f"{group.pk},{by_tag.pk}"})
        self.client.post(url, {"order": f"{by_tag.pk}"})  # of a page shown before the other was made
        self.assertEqual(list(self.cluster.restart_rules.values_list("pk", flat=True)), [group.pk, by_tag.pk])
        apart_url = reverse("keep_apart", args=[self.cluster.pk])
        self.client.post(apart_url, {"name": "Apart", "kind": "hosts", "scope": "instances", "instances": [self.web.pk, self.db.pk]})
        rule = ApartRule.objects.get()
        self.assertContains(self.client.get(apart_url, {"rule": rule.pk}), 'value="Apart"')
        self.client.post(apart_url, {"rule": rule.pk, "name": "Together", "kind": "together", "scope": "instances", "instances": [self.web.pk, self.other.pk]})
        rule = ApartRule.objects.get(pk=rule.pk)
        self.assertEqual((rule.name, rule.kind, self.names(rule.instances.all())), ("Together", "together", ["other", "web"]))

    def test_protection_of_all_clusters(self):
        far = Compute.objects.create(name="h2", hostname="h2", login="root", datacenter="S", customer="D", cluster="far", type=2)
        Instance.objects.create(compute=far, name="remote", uuid="remote")
        names = lambda query: self.names(vm for vm, _parts in self.client.get(reverse("protection") + query).context["rows"])  # noqa: E731
        self.assertEqual((names(""), names("?scope=org:D")), (["db", "other", "remote", "web"], ["remote"]))
        self.assertRedirects(self.client.get(reverse("protection"), {"scope": self.cluster.pk}), reverse("protection") + self.scope)
        self.assertEqual(names(self.scope + "&group=Shop"), ["db", "web"])
        self.assertRedirects(self.client.get(reverse("protection"), {"scope": "group:" + json.dumps(self.shop[0])}), reverse("protection") + self.scope + "&group=Shop")
        self.client.post(reverse("cover_add", args=[0, "order"]), {"vm": [self.web.pk, Instance.objects.get(name="remote").pk]})
        self.assertEqual(StartOrder.objects.count(), 2)

    def test_the_plan_by_mail(self):
        url = reverse("plan_mail", args=[self.cluster.pk])
        self.client.post(url, {"to": "me@example.com, wrong"})
        self.assertEqual(Cluster.objects.get(pk=self.cluster.pk).plan_mail, {})
        self.client.post(url, {"to": "me@example.com"})

        def work(at):
            plan_mail._next = 0
            with patch("computes.plan_mail.time.time", return_value=at), patch.object(Compute, "status", False):
                plan_mail.run()
            return len(mail.outbox)
        self.assertEqual([work(0), work(1800), work(3700), work(7400)], [0, 0, 1, 1])
        name, page, kind = mail.outbox[0].attachments[0]
        self.assertTrue(name.endswith(".html"))
        self.assertIn("ipmitool" if self.host.bmc_address else "virsh", page)
        StartOrder.objects.create(instance=self.web, place=1)  # a change waits until it has settled
        self.assertEqual([work(8000), work(9000), work(11700)], [1, 1, 2])
        self.assertIn("have changed", mail.outbox[1].body)
        self.assertEqual([work(11700 + 86400 * 29), work(11700 + 86400 * 31)], [2, 3])

    def test_the_recovery_plan(self):
        Compute.objects.filter(pk=self.host.pk).update(bmc_address="192.0.2.77", bmc_login="oper", bmc_password="verysecret")
        StartOrder.objects.create(instance=self.web, place=2)
        backup = Backup.objects.create(target=self.target, instance=self.web, vm_uuid="web", vm_name="web", compute_name="h1", state=Backup.READY)
        with patch.object(Compute, "status", False):
            page = self.client.get(reverse("recovery_plan") + self.scope)
            file = self.client.get(reverse("recovery_plan") + self.scope + "&download=1")
        self.assertEqual([vm.name for vm in page.context["vms"]], ["web", "db", "other"])
        for answer in (page, file):
            self.assertContains(answer, "ipmitool -I lanplus -H 192.0.2.77 -U oper -a chassis power on")
            self.assertContains(answer, backup.prefix)
            self.assertContains(answer, "2 VMs have no backup.")
            self.assertNotContains(answer, "verysecret")
        self.assertIn("attachment", file["Content-Disposition"])
        self.assertNotContains(file, "<script")

    def test_a_missed_start_is_made_up_for(self):
        from operations.models import Operation

        now = timezone.now()
        def row(action, hours, vm=self.web):
            return PowerSchedule.objects.create(instance=vm, uuid=vm.uuid, owner=None, action=action, due=now - timedelta(hours=hours), daily=True)
        with patch("instances.schedules.jobs.submit") as submit:
            for rows, done in (([("start", 3)], ["instance.start"]), ([("start", 13)], []), ([("shutdown", 3)], []), ([("start", 3), ("shutdown", 1)], [])):
                with self.subTest(rows=rows):
                    PowerSchedule.objects.all().delete()
                    submit.reset_mock()
                    for one in rows:
                        row(*one)
                    run_schedules()
                    self.assertEqual([call.args[0] for call in submit.call_args_list], done)
                    self.assertTrue(all(one.due > now and one.at for one in PowerSchedule.objects.all()))
            PowerSchedule.objects.all().delete()
            submit.side_effect = Busy([])
            late = row("start", 1)
            run_schedules()
            late.refresh_from_db()
            self.assertLess(late.due, now)  # tried again at the next pass
        self.assertFalse(Operation.objects.filter(kind="instance.start").exists())

    def test_a_daily_time_stays_when_the_clocks_change(self):
        zone = ZoneInfo("Europe/Stockholm")
        with patch("instances.schedules.timezone.get_default_timezone", return_value=zone):
            for day, hour in ((datetime(2026, 3, 28, 7, tzinfo=zone), 7), (datetime(2026, 10, 24, 7, tzinfo=zone), 7)):
                after = following(day, time(7), day)
                self.assertEqual((after.astimezone(zone).hour, after.astimezone(zone).day), (hour, day.day + 1))

    def test_when_a_vm_starts_is_in_one_place(self):
        self.assertIn("order_add", _order_links(SimpleNamespace(user=self.boss), self.web))
