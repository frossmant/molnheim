from types import SimpleNamespace

from django.test import SimpleTestCase

from networks.map import cards, drawn, uplinks

IFACES = [{"name": "br0", "type": "bridge", "link": "up", "members": [{"name": "bond0", "link": "up"}, {"name": "vnet3", "link": "up"}]},
          {"name": "bond0", "type": "bond", "link": "up", "members": [{"name": "eth0", "link": "up"}, {"name": "eth1", "link": "down"}]}]
NET = {"name": "lan", "mode": "bridge", "device": "br0", "status": True, "profile": {"portgroups": (("dmz", "no", ("", (("30", ""),)), ""),), "vlan": ("", ())}}


class MapTests(SimpleTestCase):
    def test_from_the_ports_to_the_vms(self):
        self.assertEqual(uplinks("br0", IFACES), [("eth0", "up"), ("eth1", "down")])
        self.assertEqual(uplinks("eth5", None), [])
        host = SimpleNamespace(pk=1, name="kvm01")
        xml = "<domain><devices><interface type='network'><source network='lan'/></interface><interface type='network'><source network='lan' portgroup='dmz'/></interface>" \
              "<interface type='bridge'><source bridge='br0'/><vlan><tag id='7'/></vlan></interface><interface type='user'/></devices></domain>"
        self.assertEqual(len(cards(xml)), 3)
        found = drawn([host], [([NET], IFACES)], [(SimpleNamespace(pk=5, name="app", compute_id=1, running_id="x"), xml)])
        self.assertEqual([(row["column"], row["name"]) for row in found["nodes"]],
                         [(0, "kvm01 · eth0"), (0, "kvm01 · eth1"), (1, "lan"), (2, "VLAN 30"), (2, "VLAN 7"), (3, "app")])
        self.assertIn(("net:lan", "vm:5"), found["links"])
        self.assertEqual(len(found["links"]), 7)
