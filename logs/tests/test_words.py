from django.test import SimpleTestCase

from logs.words import RULES, told


class WordsTests(SimpleTestCase):
    def test_the_lines_of_a_vm(self):
        for message, said, kind in (
            ("VM app: power on", "Power on", "power"),
            ("VM app: power off: not running", "Shut down: not running", "power"),
            ("VM app: fix settings: file:vda", "Fix its settings: disk vda", "settings"),
            ("VM app: fix settings: crash, vcpu 6, nic:52:54:00:00:00:01", "Fix its settings: what happens after a crash, 6 vCPUs, network card 52:54:00:00:00:01", "settings"),
            ("VM app: fix settings: agent (failed)", "Fix its settings: guest agent", "settings"),
            ("VM app: group Cinqore AB / Access / Apps → Cinqore AB / Apps", "Move it to the group Cinqore AB / Apps", "other"),
            ("VM app: group Web → —", "Take it out of its group", "other"),
            ("VM app: backed up to nas_pool (frozen)", "Back up to nas_pool, file systems frozen", "backup"),
            ("VM app: back up to nas_pool (failed)", "Back up to nas_pool", "backup"),
            ("VM app: remove CD-ROM hdc", "Remove the CD-ROM drive hdc", "settings"),
            ("VM app: add CD-ROM sda with debian.iso", "Add the CD-ROM drive sda with debian.iso", "settings"),
            ("VM app: set vCPUs to 4 (maximum 8)", "Set 4 vCPUs", "settings"),
            ("VM app: migrate (live, auto converge) to kvm02: refused", "Migrate to kvm02: refused", "other"),
            ("VM app: take external snapshot before: update", "Take the snapshot before: update", "backup"),
            ("VM app: power on (added 2 PCIe slots)", "Power on (added 2 PCIe slots)", "power"),
            ("VM app: something of a later version", "Something of a later version", "other"),
        ):
            with self.subTest(message=message):
                self.assertEqual(told(message, "VM app"), (said, kind))

    def test_each_rule_has_the_words_its_text_names(self):
        import re
        for rule, text, _kind in RULES:
            self.assertLessEqual(set(re.findall(r"%\((\w+)\)s", text)), set(rule.groupindex), text)
