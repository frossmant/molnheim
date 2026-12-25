"""The Health page's rules: the built-in ones changed, turned off, removed and put back, and an administrator's own."""
import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from lxml import etree

from computes.models import Compute, Tag
from instances import rules
from instances.fixes import seen
from instances.models import HealthRule, HostSample, Instance, SavedConfig
from instances.tests.test_fixes import UUID, XML, proxy_of
from instances.tuning import signature


class RulesTestCase(TestCase):
    def setUp(self):
        self.compute = Compute.objects.create(name="rule-host", hostname="192.0.2.61", login="root", password="", type=1)
        self.vm = Instance.objects.create(compute=self.compute, name="win", uuid=UUID)
        SavedConfig.objects.create(instance=self.vm, xml=XML, digest="x")
        self.client.force_login(get_user_model().objects.create_superuser("rule_admin", "a@example.com", "pw"))
        self.proxy = proxy_of(XML)
        self.proxy.get_max_memory = lambda: 1 << 40
        patcher = mock.patch.object(Instance, "proxy", new=self.proxy)
        patcher.start()
        self.addCleanup(patcher.stop)

    def form(self, *conditions, **more):
        return {"name": "Mine", "text": "Look at it.", "level": "warning", "page": "configuration", "each": "vm", "match_any": "", "on_vm": "on",
                "action": "", "conditions": json.dumps([dict(zip(("field", "op", "value", "path"), row)) for row in conditions]), **more}

    def save(self, slug, *conditions, **more):
        url = reverse("health_rule", args=[slug]) if slug else reverse("health_rule_new")
        return self.client.post(url, self.form(*conditions, **more))

    def add(self, *conditions, **more):
        self.assertRedirects(self.save("", *conditions, **more), reverse("health_rules"))
        return list(rules.all_rules().values())[-1]

    def change(self, slug, action):
        self.assertRedirects(self.client.post(reverse("health_rule_change", args=[slug]), {"action": action}), reverse("health_rules"))

    def kinds(self):
        page = self.client.get(reverse("tuning_review", args=[self.vm.pk]))
        return {finding.kind for finding in page.context["visible"]}

    def definition(self):
        return etree.fromstring(self.proxy.instance.XMLDesc(0))

    def fix(self, finding):
        sign = signature(self.vm, finding.key, finding.value)
        page = etree.HTML(self.client.get(reverse("instances:suggested_fixes", args=[self.vm.pk]), {"finding": sign}).content.decode())
        fixes = page.xpath("//input[@name='fix']/@value")
        self.assertEqual(page.xpath("//input[@name='finding']/@value"), [sign])
        self.client.post(reverse("instances:apply_fixes", args=[self.vm.pk]), {"fix": fixes, "finding": sign, "seen": seen(self.proxy.instance.XMLDesc(0))})
        return fixes

    def test_every_rule_is_whole(self):
        for rule in rules.BUILTIN.values():
            with self.subTest(rule=rule.slug):
                self.assertIn(rule.action, rules.ACTIONS)
                for condition in rule.conditions:
                    field = rules.FIELDS[condition["field"]]
                    self.assertIn(field.each, ("vm", rule.each))
                    self.assertIn(condition["op"], rules.OPS[field.kind])
                self.assertTrue(rules.described(rule))
                self.assertEqual(self.client.get(reverse("health_rule", args=[rule.slug])).status_code, 200)
        self.assertContains(self.client.get(reverse("health_rules")), "Disk on an emulated controller")
        from instances.fixes import CHANGES
        self.assertEqual(set(CHANGES), set(rules.ACTIONS) - {""})

    def test_a_built_in_rule_saved_as_it_is_stays_the_panels(self):
        for rule in rules.BUILTIN.values():
            data = self.client.get(reverse("health_rule", args=[rule.slug])).context["form"].initial
            data = {**data, "on_vm": "on"} if data["on_vm"] else {key: value for key, value in data.items() if key != "on_vm"}
            with self.subTest(rule=rule.slug):
                self.assertRedirects(self.client.post(reverse("health_rule", args=[rule.slug]), data), reverse("health_rules"))
                self.assertFalse(rules.all_rules()[rule.slug].changed)

    def test_a_built_in_rule_is_turned_off_changed_removed_and_put_back(self):
        self.assertIn("disk", self.kinds())
        self.change("disk-emulated", "off")
        self.assertNotIn("disk", self.kinds())
        self.change("disk-emulated", "on")
        self.assertIn("disk", self.kinds())
        self.save("disk-emulated", ("disk_bus", "is", ["ide"]), action="bus", wanted="scsi")
        rule = rules.all_rules()["disk-emulated"]
        self.assertEqual((rule.name, rule.wanted, rule.changed, rule.each), ("Mine", "scsi", True, "disk"))
        self.assertNotIn("disk", self.kinds())  # the disk is on SATA
        self.change("disk-emulated", "remove")
        self.assertContains(self.client.get(reverse("health_rules")), "Put back")
        self.change("disk-emulated", "reset")
        self.assertIn("disk", self.kinds())
        self.assertFalse(HealthRule.objects.exists())

    def test_what_was_acknowledged_before_the_rules_stays_so(self):
        self.vm.tuning_ack = {"on_crash": signature(self.vm, "on_crash", "restart")}
        self.vm.save(update_fields=["tuning_ack"])
        self.assertNotIn("on_crash", self.kinds())

    def test_an_own_rule_finds_and_fixes_each_disk(self):
        rule = self.add(("disk_discard", "is-not", ["unmap"]), ("disk_source", "is", ["file"]), each="disk", action="discard", wanted="unmap")
        found = rules.check(rules.Facts(self.vm), [rule])
        self.assertEqual([(row.key, row.value, row.title) for row in found], [(f"{rule.slug}-sda", "default", "Mine · sda")])
        self.vm.note_findings(XML)
        self.assertIn([f"{rule.slug}-sda", "default", "Mine · sda"], self.vm.open_findings)
        self.assertEqual(self.fix(found[0]), ["discard:sda"])
        disk = self.definition().xpath("devices/disk[target/@dev='sda']")[0]
        self.assertEqual(disk.find("driver").get("discard"), "unmap")
        self.assertFalse(rules.check(rules.Facts(Instance.objects.get(pk=self.vm.pk)), [rule]))
        self.change(rule.slug, "remove")  # one of their own is deleted
        self.assertFalse(HealthRule.objects.exists())

    def test_changes_of_an_own_rule(self):
        self.proxy.instance.XMLDesc(0)
        for action, wanted, each, path, value in (
                ("rng", "", "vm", "devices/rng/backend/text()", "/dev/urandom"), ("balloon", "none", "vm", "devices/memballoon/@model", "none"),
                ("cache", "none", "disk", "devices/disk[target/@dev='vda']/driver/@cache", "none"),
                ("io", "threads", "disk", "devices/disk[target/@dev='vda']/driver/@io", "threads"),
                ("queues", "4", "nic", "devices/interface/driver/@queues", "4"),
                ("nic", "e1000e", "nic", "devices/interface/model/@type", "e1000e"),
                ("crash", "destroy", "vm", "on_crash/text()", "destroy"),
                ("video", "virtio", "video", "devices/video/model/@type", "virtio"),
                ("xml", "cputune/shares=512", "vm", "cputune/shares/text()", "512"),
                ("xml", "driver/@iothread=1", "disk", "devices/disk[target/@dev='vda']/driver/@iothread", "1")):
            with self.subTest(action=action, wanted=wanted):
                rule = self.add(("name", "is", ["win"]), each=each, action=action, wanted=wanted)
                self.fix(rules.check(rules.Facts(Instance.objects.get(pk=self.vm.pk)), [rule])[0])
                self.assertEqual(self.definition().xpath(path)[0], value)

    def test_conditions(self):
        self.vm.tags.add(Tag.objects.create(name="prod"))
        facts = rules.Facts(self.vm)
        for field, op, value, so in (
                ("os", "is", ["windows"], True), ("os", "is-not", ["windows"], False), ("name", "starts", ["WI", "x"], True), ("tag", "is", ["prod"], True),
                ("tag", "is-not", ["prod"], False), ("tag", "contains", ["ro"], True), ("chipset", "is", ["q35"], True), ("firmware", "is", ["bios"], True),
                ("tpm", "is", False, True), ("rng", "is", True, False), ("required_features", "unset", None, True), ("machine", "set", None, True),
                ("vcpus", "gt", 0, False), ("memory", "lt", 9999, False),  # not in this definition: not known, so not so
                ("cpu_peak", "lt", 100, False), ("snapshot_age", "gt", 0, False)):
            with self.subTest(field=field, op=op):
                self.assertEqual(rules.holds(rules.when(field, op, value), facts, None), so)
        condition = rules.when("xml", "is", ["e1000"], path="devices/interface/model/@type")
        self.assertTrue(rules.holds(condition, facts, None))
        self.assertFalse(rules.holds({**condition, "path": "string(concat("}, facts, None))
        both = [rules.when("os", "is", ["linux"]), rules.when("tpm", "is", False)]
        rule = rules.Rule("x", "x", "", tuple(both))
        self.assertFalse(rules.check(facts, [rule]))
        self.assertTrue(rules.check(facts, [rules.dataclasses.replace(rule, match_any=True)]))

    def test_a_rule_that_cannot_be_is_refused(self):
        good = ("tpm", "is", True)
        for conditions, more in (((), {}), ((("nope", "is", 1),), {}), ((("disk_bus", "is", ["ide"]),), {}), ((("vcpus", "gt", "x"),), {}),
                                 ((("os", "is", ["dos"]),), {}), ((("xml", "is", ["a"], "//["),), {}), ((("name", "is", []),), {}),
                                 ((good,), {"action": "bus", "wanted": "virtio"}), ((good,), {"action": "crash", "wanted": "explode"}),
                                 ((good,), {"action": "vcpus", "wanted": "-1"}), ((good,), {"action": "xml", "wanted": "devices/hostdev/@x=1"}),
                                 ((good,), {"action": "xml", "wanted": "a[1]=1"}), ((good,), {"name": ""})):
            with self.subTest(conditions=conditions, more=more):
                self.assertContains(self.save("", *conditions, **more), "alert-danger")
        self.assertFalse(HealthRule.objects.exists())

    def test_a_rule_is_tried_without_being_saved_or_asking_a_host(self):
        with mock.patch.object(Instance, "proxy", new=None):
            page = self.client.post(reverse("health_rule_test"), self.form(("nic_model", "is", ["e1000"]), each="nic"))
        self.assertContains(page, "Finds something in 1 of 1 VMs.")
        self.assertContains(page, "52:54:00:00:00:51")
        self.assertContains(self.client.post(reverse("health_rule_test"), self.form(("tpm", "is", True))), "Finds nothing")
        self.assertContains(self.client.post(reverse("health_rule_test"), self.form()), "Add at least one condition.")
        self.assertFalse(HealthRule.objects.exists())

    def test_two_rules_that_change_the_same_offer_it_once(self):
        self.add(("disk_bus", "is", ["sata"]), each="disk", action="bus", wanted="scsi")
        page = etree.HTML(self.client.get(reverse("instances:suggested_fixes", args=[self.vm.pk])).content.decode())
        self.assertEqual(page.xpath("//input[@name='fix'][@value='bus:sda']/@value"), ["bus:sda"])

    def test_only_superusers(self):
        self.client.force_login(get_user_model().objects.create_user("rule_user"))
        for name, args in (("health_rules", []), ("health_rule_new", []), ("health_rule", ["i440fx"])):
            self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 403)
        for name, args in (("health_rule_change", ["i440fx"]), ("health_rule_test", [])):
            self.assertEqual(self.client.post(reverse(name, args=args), {"action": "off"}).status_code, 403)

    def test_the_host_forecast_tells_when_a_host_is_full(self):
        from datetime import timedelta

        from django.utils import timezone

        for days in range(20):
            row = HostSample.objects.create(compute=self.compute, online=True, cpu=20, memory=80 - days)
            HostSample.objects.filter(pk=row.pk).update(at=timezone.now() - timedelta(days=days))
        page = self.client.get(reverse("tuning"), {"tab": "hosts"})
        self.assertRedirects(page, reverse("forecast"))
        page = self.client.get(reverse("forecast", args=["memory"]))
        self.assertEqual(page.context["level"]["seen"]["left"], 10)
        self.assertContains(page, "in 10 days")
        self.assertContains(page, "+7.0 points")


class SwitchesTestCase(TestCase):
    """The Settings dialog's switches are saved together, and only those changed."""

    def test_only_what_was_changed_is_saved(self):
        host = Compute.objects.create(name="switch-host", hostname="192.0.2.62", login="root", password="", type=1)
        vm = Instance.objects.create(compute=host, name="switch", uuid=UUID)
        self.client.force_login(get_user_model().objects.create_superuser("switch_admin", "a@example.com", "pw"))
        proxy = mock.Mock()
        with mock.patch.object(Instance, "proxy", new=proxy):
            response = self.client.post(reverse("instances:set_switches", args=[vm.pk]), {
                "tab": "boot_opt", "was-tpm": "", "tpm": "1", "was-rng": "1", "was-bootmenu": "1", "bootmenu": "1", "was-autostart": ""})
            self.assertTrue(response["Location"].endswith("#boot_opt"))
            proxy.set_tpm.assert_called_once_with(True)
            proxy.set_rng.assert_called_once_with(False)
            proxy.set_bootmenu.assert_not_called()
            proxy.set_autostart.assert_not_called()
            self.client.post(reverse("instances:set_switches", args=[vm.pk]), {
                "tab": "advanced", "was-guest_agent": "1", "guest_agent": "1", "was-on_crash": "", "on_crash": "destroy"})
            proxy.set_on_crash.assert_called_once_with("destroy")
            proxy.remove_guest_agent.assert_not_called()
