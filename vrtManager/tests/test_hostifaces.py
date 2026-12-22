"""Host interfaces on a host whose libvirt has no interface driver (openSUSE Leap 16): read
from the host itself over the SSH login of the connection (vrtManager/hostifaces.py), shown
read-only. No host is reached: ssh is replaced by a recorded reading."""

import os
import subprocess
from unittest import TestCase
from unittest.mock import MagicMock, patch
from xml.etree import ElementTree

import libvirt

from vrtManager import hostifaces
from vrtManager.connection import wvmConnect
from vrtManager.interface import interface_info, running_xml

SOCKET = "Failed to connect socket to '/var/run/libvirt/virtinterfaced-sock': No such file or directory"

# a host with an Open vSwitch bridge br0 (uplink bond0, all VLANs; internal port mgt0 on VLAN 100;
# a VM's tap), a VLAN bond0.700 and a port without carrier, as ip / ovs-vsctl / nmcli report them
READING = """### ip
[{"ifname":"lo","flags":["LOOPBACK","UP","LOWER_UP"],"mtu":65536,"link_type":"loopback","address":"00:00:00:00:00:00","addr_info":[]},
 {"ifname":"eth0","flags":["BROADCAST","SLAVE","UP","LOWER_UP"],"mtu":9000,"master":"bond0","link_type":"ether","address":"02:00:00:00:00:01","linkinfo":{"info_slave_kind":"bond","info_slave_data":{"state":"ACTIVE"}},"addr_info":[]},
 {"ifname":"eth1","flags":["BROADCAST","SLAVE","UP","LOWER_UP"],"mtu":9000,"master":"bond0","link_type":"ether","address":"02:00:00:00:00:01","linkinfo":{"info_slave_kind":"bond","info_slave_data":{"state":"BACKUP"}},"addr_info":[]},
 {"ifname":"eth9","flags":["NO-CARRIER","BROADCAST","UP"],"mtu":1500,"link_type":"ether","address":"02:00:00:00:00:09","addr_info":[]},
 {"ifname":"bond0","flags":["MASTER","UP","LOWER_UP"],"mtu":9000,"master":"ovs-system","link_type":"ether","address":"02:00:00:00:00:01","linkinfo":{"info_kind":"bond","info_data":{"mode":"active-backup"},"info_slave_kind":"openvswitch"},"addr_info":[]},
 {"ifname":"bond0.700","link":"bond0","flags":["UP","LOWER_UP"],"mtu":9000,"link_type":"ether","address":"02:00:00:00:00:01","linkinfo":{"info_kind":"vlan","info_data":{"id":700}},"addr_info":[{"family":"inet","local":"10.7.0.5","prefixlen":24,"scope":"global"}]},
 {"ifname":"ovs-system","flags":["BROADCAST"],"mtu":1500,"link_type":"ether","address":"02:00:00:00:00:aa","linkinfo":{"info_kind":"openvswitch"},"addr_info":[]},
 {"ifname":"br0","flags":["UP","LOWER_UP"],"mtu":9000,"link_type":"ether","address":"02:00:00:00:00:01","linkinfo":{"info_kind":"openvswitch"},"addr_info":[]},
 {"ifname":"mgt0","flags":["UP","LOWER_UP"],"mtu":9000,"link_type":"ether","address":"02:00:00:00:00:02","linkinfo":{"info_kind":"openvswitch"},"addr_info":[{"family":"inet","local":"10.0.0.5","prefixlen":24,"scope":"global"},{"family":"inet6","local":"fe80::1","prefixlen":64,"scope":"link"}]},
 {"ifname":"vnet0","flags":["UP","LOWER_UP"],"mtu":9000,"master":"ovs-system","link_type":"ether","address":"fe:00:00:00:00:01","linkinfo":{"info_kind":"tun","info_slave_kind":"openvswitch"},"addr_info":[]}]
### speed
eth0 25000
eth9 -1
### ovs-bridge
{"data":[["br0",["set",[["uuid","p1"],["uuid","p2"],["uuid","p3"],["uuid","p4"]]]]],"headings":["name","ports"]}
### ovs-port
{"data":[[["uuid","p1"],"br0",["set",[]],["set",[]],["uuid","i1"]],[["uuid","p2"],"port-bond0",["set",[]],["set",[]],["uuid","i2"]],[["uuid","p3"],"port-mgt0",100,["set",[]],["uuid","i3"]],[["uuid","p4"],"vnet0",100,["set",[]],["uuid","i4"]]],"headings":["_uuid","name","tag","trunks","interfaces"]}
### ovs-iface
{"data":[[["uuid","i1"],"br0","internal"],[["uuid","i2"],"bond0","system"],[["uuid","i3"],"mgt0","internal"],[["uuid","i4"],"vnet0",""]],"headings":["_uuid","name","type"]}
### nm mgt0
connection.autoconnect:yes
ipv4.method:manual
ipv6.method:disabled
### nm br0
connection.autoconnect:yes
"""


def no_driver_conn(uri="qemu+ssh://root@kvm01/system"):
    """A libvirt connection to a host without the interface driver."""
    conn = MagicMock()
    conn.getURI.return_value = uri
    for name in ("listAllInterfaces", "interfaceLookupByName", "interfaceDefineXML"):
        getattr(conn, name).side_effect = libvirt.libvirtError(SOCKET)
    return conn


class HostReadingTestCase(TestCase):
    def setUp(self):
        hostifaces._cache.clear()
        self.addCleanup(hostifaces._cache.clear)
        self.ran = []

        def run(cmd, **kwargs):
            self.ran.append((cmd, kwargs.get("input", "")))
            return subprocess.CompletedProcess(cmd, 0, stdout=READING, stderr="")

        runner = patch("vrtManager.hostifaces.subprocess.run", side_effect=run)
        runner.start()
        self.addCleanup(runner.stop)

    def infos(self, conn):
        return {i.name(): interface_info(i, ElementTree.fromstring(running_xml(i))) for i in hostifaces.all_interfaces(conn)}

    def test_the_host_s_interfaces_by_type_without_taps_and_internals(self):
        infos = self.infos(no_driver_conn())
        self.assertEqual(sorted(infos), ["bond0", "bond0.700", "br0", "eth0", "eth1", "eth9", "mgt0"])
        self.assertEqual({n: i["type"] for n, i in infos.items()},
                         {"bond0": "bond", "bond0.700": "vlan", "br0": "bridge", "eth0": "ethernet",
                          "eth1": "ethernet", "eth9": "ethernet", "mgt0": "vlan"})
        self.assertTrue(all(i["from_host"] for i in infos.values()))

    def test_an_ovs_bridge_s_ports_with_their_vlans(self):
        members = {m["name"]: m["type"] for m in self.infos(no_driver_conn())["br0"]["members"]}
        self.assertEqual(members, {"bond0": "bond, all VLANs", "mgt0": "internal, VLAN 100"})

    def test_bonds_vlans_links_and_speeds(self):
        infos = self.infos(no_driver_conn())
        self.assertEqual([(m["name"], m["type"]) for m in infos["bond0"]["members"]],
                         [("eth0", "ethernet, active"), ("eth1", "ethernet, backup")])
        self.assertEqual(infos["mgt0"]["members"][0]["name"], "br0")
        self.assertEqual(infos["bond0.700"]["members"][0]["name"], "bond0")
        self.assertEqual((infos["eth0"]["link"], infos["eth0"]["speed"]), ("up", "25000"))
        self.assertEqual((infos["eth9"]["link"], infos["eth9"]["speed"]), ("down", None))  # -1: not known

    def test_addressing_and_start_mode_from_networkmanager(self):
        mgt0 = hostifaces.interface_by_name(no_driver_conn(), "mgt0")
        running, saved = ElementTree.fromstring(mgt0.XMLDesc(0)), ElementTree.fromstring(mgt0.XMLDesc(1))
        self.assertEqual([ip.get("address") for ip in running.iter("ip")], ["10.0.0.5"])  # no link-local
        self.assertEqual(saved.find("start").get("mode"), "onboot")
        self.assertIsNotNone(saved.find("protocol[@family='ipv4']/ip"))  # manual: static
        self.assertIsNone(saved.find("protocol[@family='ipv6']"))       # disabled: none

    def test_read_over_the_connection_s_ssh_login_with_read_only_commands(self):
        hostifaces.all_interfaces(no_driver_conn("qemu+ssh://admin@kvm01:2222/system?keyfile=/k"))
        cmd, script = self.ran[0]
        self.assertEqual(cmd, ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=8",
                               "-p", "2222", "-l", "admin", "-i", "/k", "kvm01", "sh", "-s"])
        for change in ("add-", "del-", "-- set", " set ", "connection up", "connection down", "link set", "addr add"):
            self.assertNotIn(change, script)

    def test_a_reading_serves_a_page_s_calls(self):
        conn = no_driver_conn()
        hostifaces.all_interfaces(conn)
        hostifaces.interface_by_name(conn, "eth0")
        self.assertEqual(len(self.ran), 1)

    def test_an_unknown_name_is_libvirt_s_no_interface(self):
        with self.assertRaises(libvirt.libvirtError) as raised:
            hostifaces.interface_by_name(no_driver_conn(), "nope")
        self.assertEqual(raised.exception.get_error_code(), libvirt.VIR_ERR_NO_INTERFACE)

    def test_other_errors_and_connections_are_left_as_they_were(self):
        conn = MagicMock()
        conn.listAllInterfaces.side_effect = libvirt.libvirtError("Cannot recv data")
        with self.assertRaises(libvirt.libvirtError):
            hostifaces.all_interfaces(conn)
        self.assertEqual(hostifaces.all_interfaces(no_driver_conn("qemu+tcp://kvm01/system")), [])
        with patch.dict(os.environ, {"MOLNHEIM_HOST_INTERFACES": "0"}):
            self.assertEqual(hostifaces.all_interfaces(no_driver_conn()), [])
        self.assertEqual(self.ran, [])

    def test_a_host_without_the_driver_cannot_change_interfaces(self):
        connect = wvmConnect.__new__(wvmConnect)
        with patch.object(wvmConnect, "wvm", no_driver_conn(), create=True):
            self.assertFalse(connect.can_change_interfaces())
