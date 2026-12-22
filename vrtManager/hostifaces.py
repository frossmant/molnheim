"""Host network interfaces on hosts whose libvirt has no interface driver.

openSUSE Leap 16 ships no virtinterfaced: libvirt then answers every interface call with
"Failed to connect socket to '.../virtinterfaced-sock'". The panel reads the host's own view
instead, over the SSH login of its qemu+ssh connection (read-only commands):

  ip -j -d addr       kernel devices: ethernet, bonds, VLANs, bridges, MTU, MAC, link, addresses
  ovs-vsctl           Open vSwitch bridges, their ports, VLAN tags and trunks (when installed)
  nmcli               NetworkManager: start on boot, IPv4/IPv6 method (when installed)

and hands it on as objects with the calls the panel makes of a libvirt virInterface (name,
MACString, XMLDesc, isActive). Nothing on the host is changed: such a host's interfaces are
shown read-only (can_change_interfaces answers no). A connection other than SSH, or
MOLNHEIM_HOST_INTERFACES=0, lists none, as before.
"""
import json
import logging
import os
import subprocess
import threading
import time
import urllib.parse
from xml.sax.saxutils import quoteattr

from libvirt import (
    VIR_CONNECT_LIST_INTERFACES_ACTIVE,
    VIR_CONNECT_LIST_INTERFACES_INACTIVE,
    VIR_ERR_ERROR,
    VIR_ERR_NO_INTERFACE,
    VIR_FROM_INTERFACE,
    libvirtError,
)

log = logging.getLogger(__name__)

TTL = 30            # seconds one host's reading is reused (a page asks several times)
SSH_TIMEOUT = 25    # seconds for the whole remote read

# Read-only commands. The braces make sh read the whole script before running it, with stdin
# from /dev/null, so no command can swallow the rest of the script (it arrives on stdin).
REMOTE = r"""{
export LC_ALL=C PATH=/usr/sbin:/usr/bin:/sbin:/bin
echo '### ip'
ip -j -d addr show 2>/dev/null
echo
echo '### speed'
for d in /sys/class/net/*; do s=$(cat "$d/speed" 2>/dev/null) && echo "${d##*/} $s"; done
if command -v ovs-vsctl >/dev/null 2>&1; then
    echo '### ovs-bridge'
    ovs-vsctl -f json --columns=name,ports list Bridge 2>/dev/null
    echo
    echo '### ovs-port'
    ovs-vsctl -f json --columns=_uuid,name,tag,trunks,interfaces list Port 2>/dev/null
    echo
    echo '### ovs-iface'
    ovs-vsctl -f json --columns=_uuid,name,type list Interface 2>/dev/null
    echo
fi
if command -v nmcli >/dev/null 2>&1; then
    nmcli -t -f UUID,DEVICE,AUTOCONNECT connection show --active 2>/dev/null |
    while IFS=: read -r u d a; do
        echo "### nm $d"
        echo "connection.autoconnect:$a"
        nmcli -t -f ipv4.method,ipv6.method connection show "$u" 2>/dev/null
    done
fi
} </dev/null
"""

# kernel device kinds that are not host interfaces of their own (VM taps, containers, tunnels)
SKIP_KINDS = {"tun", "veth", "macvtap", "macvlan", "ipvlan", "dummy", "vxlan", "gre", "gretap",
              "ipip", "sit", "ip6tnl", "wireguard", "geneve", "vrf", "ifb", "nlmon"}
SKIP_PREFIXES = ("vnet", "macvtap", "veth")

_cache = {}
_cache_lock = threading.Lock()


# ---------------------------------------------------------------------------- reading the host
def _sections(text):
    """'### name' headed blocks; a name may come more than once (nm per connection)."""
    out, cur, buf = {}, None, []
    for line in text.splitlines():
        if line.startswith("### "):
            if cur is not None:
                out.setdefault(cur, []).append("\n".join(buf))
            cur, buf = line[4:].strip(), []
        else:
            buf.append(line)
    if cur is not None:
        out.setdefault(cur, []).append("\n".join(buf))
    return out


def _ovs_val(v):
    """OVSDB JSON: ["uuid", u] -> u, ["set", [...]] -> list, ["map", [...]] -> dict."""
    if isinstance(v, list) and len(v) == 2 and v[0] in ("uuid", "set", "map"):
        if v[0] == "uuid":
            return v[1]
        if v[0] == "set":
            return [_ovs_val(x) for x in v[1]]
        return {k: _ovs_val(x) for k, x in v[1]}
    return v


def _ovs_list(v):
    v = _ovs_val(v)
    return v if isinstance(v, list) else [v]


def _ovs_rows(text):
    try:
        doc = json.loads(text or "{}")
    except ValueError:
        return []
    heads = doc.get("headings", [])
    return [dict(zip(heads, row)) for row in doc.get("data", [])]


def _kind(link):
    return (link.get("linkinfo") or {}).get("info_kind") or ""


def _listed(name, link):
    return (link.get("link_type") == "ether" and name != "ovs-system"
            and not name.startswith(SKIP_PREFIXES) and _kind(link) not in SKIP_KINDS)


def _is_tap(name, link):
    return name.startswith(SKIP_PREFIXES) or _kind(link) in ("tun", "macvtap")


def parse(text):
    """The host reading (REMOTE's output) as a list of HostIface."""
    sec = _sections(text)

    def one(name):
        blocks = sec.get(name)
        return blocks[0] if blocks else ""

    try:
        links = json.loads(one("ip").strip() or "[]")
    except ValueError:
        links = []
    dev = {link["ifname"]: link for link in links if isinstance(link, dict) and link.get("ifname")}

    speed = {}
    for line in one("speed").splitlines():
        parts = line.split()
        if len(parts) == 2:
            speed[parts[0]] = parts[1]

    # Open vSwitch: interfaces by uuid, ports by uuid, bridges by name; the port of each interface
    oif = {_ovs_val(r.get("_uuid")): (r.get("name"), r.get("type") or "") for r in _ovs_rows(one("ovs-iface"))}
    oport = {}
    for r in _ovs_rows(one("ovs-port")):
        tag = _ovs_val(r.get("tag"))
        oport[_ovs_val(r.get("_uuid"))] = {
            "name": r.get("name"),
            "tag": tag if isinstance(tag, int) else None,
            "trunks": sorted(t for t in _ovs_list(r.get("trunks")) if isinstance(t, int)),
            "ifaces": [oif[u] for u in _ovs_list(r.get("interfaces")) if u in oif],
        }
    obridge, port_of = {}, {}
    for r in _ovs_rows(one("ovs-bridge")):
        ports = [oport[u] for u in _ovs_list(r.get("ports")) if u in oport]
        obridge[r.get("name")] = ports
        for port in ports:
            for iname, _itype in port["ifaces"]:
                port_of[iname] = (r.get("name"), port)

    # NetworkManager per device; a device can have two active connections (an OVS bridge and its
    # internal interface): the values set in either count
    nm = {}
    for key, blocks in sec.items():
        if not key.startswith("nm "):
            continue
        entry = nm.setdefault(key[3:].strip(), {})
        for block in blocks:
            for line in block.splitlines():
                k, _, v = line.partition(":")
                k, v = k.strip(), v.strip()
                if k and v and not entry.get(k):
                    entry[k] = v

    def state(link):
        return "up" if "LOWER_UP" in (link.get("flags") or []) else "down"

    def member(name, typ):
        link = dev.get(name, {})
        return {"name": name, "type": typ, "mac": link.get("address"),
                "link": state(link) if link else None, "speed": speed.get(name)}

    def base_type(name, itype=""):
        k = _kind(dev.get(name, {}))
        if k == "openvswitch" or itype == "internal":
            return "internal"
        if k in ("bond", "vlan", "bridge", "team"):
            return k
        if itype and itype != "system":
            return itype            # patch, vxlan, ...
        return "ethernet"

    def vlans_of(port):
        if port["tag"] is not None:
            return "VLAN %d" % port["tag"]
        if port["trunks"]:
            return "VLANs " + ",".join(str(t) for t in port["trunks"])
        return "all VLANs"

    def slaves(master):
        return sorted(n for n, link in dev.items() if link.get("master") == master and not _is_tap(n, link))

    out = []
    for name, link in dev.items():
        if not _listed(name, link):
            continue
        kind = _kind(link)
        members, vlan, bond_mode = [], None, None
        if kind == "openvswitch":
            if name in obridge:
                itype = "bridge"
                for port in obridge[name]:
                    for iname, ioftype in port["ifaces"]:
                        if iname == name or _is_tap(iname, dev.get(iname, {})):
                            continue    # the bridge's own interface; VM taps show as connected VMs
                        members.append(member(iname, "%s, %s" % (base_type(iname, ioftype), vlans_of(port))))
            elif name in port_of and port_of[name][1]["tag"] is not None:
                itype = "vlan"
                vlan = (port_of[name][1]["tag"], member(port_of[name][0], "OVS bridge"))
            else:
                itype = "ethernet"
        elif kind == "bridge":
            itype = "bridge"
            members = [member(n, base_type(n)) for n in slaves(name)]
        elif kind == "bond":
            itype = "bond"
            bond_mode = ((link.get("linkinfo") or {}).get("info_data") or {}).get("mode")
            for n in slaves(name):
                sd = ((dev[n].get("linkinfo") or {}).get("info_slave_data") or {})
                st = (sd.get("state") or "").lower()
                members.append(member(n, "ethernet, " + st if st else "ethernet"))
        elif kind == "vlan":
            itype = "vlan"
            vid = ((link.get("linkinfo") or {}).get("info_data") or {}).get("id")
            parent = link.get("link")
            vlan = (vid, member(parent, base_type(parent)) if parent else None)
        elif kind == "":
            itype = "ethernet"
        else:
            continue
        out.append(HostIface(name, itype, link, members, vlan, bond_mode, speed.get(name), nm.get(name)))
    return sorted(out, key=lambda i: i.name())


# ------------------------------------------------------------------- libvirt-like interface object
V4_METHOD = {"manual": "static", "auto": "dhcp"}
V6_METHOD = {"manual": "static", "auto": "autoconf", "dhcp": "dhcp"}


def _member_xml(m):
    q = quoteattr
    return "<interface type=%s name=%s>%s%s</interface>" % (
        q(m.get("type") or ""), q(m["name"]),
        "<mac address=%s/>" % q(m["mac"]) if m.get("mac") else "",
        "<link state=%s%s/>" % (q(m["link"]), " speed=%s" % q(m["speed"]) if m.get("speed") else "")
        if m.get("link") else "")


class HostIface:
    """What the panel uses of a libvirt virInterface: name(), MACString(), XMLDesc(), isActive().
    from_host: read from the host itself, not from libvirt."""

    from_host = True

    def __init__(self, name, itype, link, members, vlan, bond_mode, speed, nm):
        self._name, self._type, self._link = name, itype, link
        self._members, self._vlan, self._bond_mode = members, vlan, bond_mode
        self._speed, self._nm = speed, nm or {}

    def name(self):
        return self._name

    def MACString(self):
        return self._link.get("address") or ""

    def isActive(self):
        return 1 if "UP" in (self._link.get("flags") or []) else 0

    def XMLDesc(self, flags=0):
        return self._xml(inactive=bool(flags & 1))

    def _addresses(self):
        by_family = {"ipv4": [], "ipv6": []}
        for a in self._link.get("addr_info") or []:
            fam = {"inet": "ipv4", "inet6": "ipv6"}.get(a.get("family"))
            if fam and a.get("scope") in ("global", "site") and a.get("local"):
                by_family[fam].append((a["local"], a.get("prefixlen")))
        return by_family

    def _xml(self, inactive):
        q = quoteattr
        addrs = self._addresses()
        x = ["<interface type=%s name=%s>" % (q(self._type), q(self._name))]
        auto = self._nm.get("connection.autoconnect")
        if inactive and auto in ("yes", "no"):
            x.append("<start mode=%s/>" % q("onboot" if auto == "yes" else "none"))
        if self._link.get("address"):
            x.append("<mac address=%s/>" % q(self._link["address"]))
        if self._link.get("mtu"):
            x.append("<mtu size=%s/>" % q(str(self._link["mtu"])))
        if not inactive:
            st = "up" if "LOWER_UP" in (self._link.get("flags") or []) else "down"
            x.append("<link state=%s%s/>" % (q(st), " speed=%s" % q(self._speed) if self._speed else ""))
        for fam, table in (("ipv4", V4_METHOD), ("ipv6", V6_METHOD)):
            ips = "".join("<ip address=%s%s/>" % (q(a), " prefix=%s" % q(str(p)) if p is not None else "")
                          for a, p in addrs[fam])
            if not inactive:
                if ips:
                    x.append("<protocol family=%s>%s</protocol>" % (q(fam), ips))
                continue
            nm_method = self._nm.get(fam + ".method")
            method = table.get(nm_method) if nm_method else ("static" if ips else None)
            if method == "static":
                x.append("<protocol family=%s>%s</protocol>" % (q(fam), ips))
            elif method in ("dhcp", "autoconf"):
                x.append("<protocol family=%s><%s/></protocol>" % (q(fam), method))
        inner = "".join(_member_xml(m) for m in self._members)
        if self._type == "bridge":
            x.append("<bridge>%s</bridge>" % inner)
        elif self._type == "bond":
            x.append("<bond%s>%s</bond>" % (" mode=%s" % q(self._bond_mode) if self._bond_mode else "", inner))
        elif self._type == "vlan" and self._vlan:
            vid, parent = self._vlan
            x.append("<vlan%s>%s</vlan>" % (" tag=%s" % q(str(vid)) if vid is not None else "",
                                            _member_xml(parent) if parent else ""))
        x.append("</interface>")
        return "".join(x)


# ------------------------------------------------------------------------- fetching over SSH
def _off():
    """MOLNHEIM_HOST_INTERFACES=0 turns the SSH read off."""
    return os.environ.get("MOLNHEIM_HOST_INTERFACES", "1").strip() == "0"


def ssh_command(uri):
    """ssh arguments for a libvirt SSH URI (qemu+ssh://user@host:port/system?keyfile=...), else None."""
    u = urllib.parse.urlsplit(uri or "")
    if not u.scheme.endswith(("+ssh", "+libssh2", "+libssh")) or not u.hostname:
        return None
    query = urllib.parse.parse_qs(u.query)
    cmd = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=8"]
    if u.port:
        cmd += ["-p", str(u.port)]
    if u.username:
        cmd += ["-l", urllib.parse.unquote(u.username)]
    if query.get("keyfile"):
        cmd += ["-i", query["keyfile"][0]]
    return cmd + [u.hostname, "sh", "-s"]


def host_interfaces(conn):
    """The host's interfaces read over SSH (cached TTL seconds per host); [] when not possible."""
    if _off():
        return []
    try:
        uri = conn.getURI()
    except Exception:  # noqa: BLE001 - a connection that cannot tell has no SSH reading
        return []
    cmd = ssh_command(uri)
    if not cmd:
        return []
    with _cache_lock:
        hit = _cache.get(uri)
        if hit and time.monotonic() - hit[0] < TTL:
            return hit[1]
    ifaces = []
    try:
        r = subprocess.run(cmd, input=REMOTE, capture_output=True, text=True, timeout=SSH_TIMEOUT)
        if r.stdout.strip():
            ifaces = parse(r.stdout)
        if not ifaces:
            log.warning("host interfaces of %s: nothing read (ssh rc=%s): %s", uri, r.returncode, r.stderr.strip()[:300])
    except (OSError, subprocess.SubprocessError) as err:
        log.warning("host interfaces of %s: %s", uri, err)
    with _cache_lock:
        _cache[uri] = (time.monotonic(), ifaces)
    return ifaces


# ----------------------------------------------------------------------------- the panel's calls
def missing_driver(err):
    """Whether a libvirt error says the host has no interface driver."""
    m = str(err).lower()
    return "virtinterfaced" in m or "interface driver" in m or "no connection driver available" in m


def all_interfaces(conn, flags=0):
    """conn.listAllInterfaces(flags); on a host without the interface driver the interfaces read
    from the host (host_interfaces). Any other libvirt error is raised."""
    try:
        return conn.listAllInterfaces(flags)
    except libvirtError as err:
        if not missing_driver(err):
            raise
    ifaces = host_interfaces(conn)
    if flags & VIR_CONNECT_LIST_INTERFACES_ACTIVE and not flags & VIR_CONNECT_LIST_INTERFACES_INACTIVE:
        return [i for i in ifaces if i.isActive()]
    if flags & VIR_CONNECT_LIST_INTERFACES_INACTIVE and not flags & VIR_CONNECT_LIST_INTERFACES_ACTIVE:
        return [i for i in ifaces if not i.isActive()]
    return ifaces


def interface_by_name(conn, name):
    """conn.interfaceLookupByName(name), or the host's interface of that name on a host without
    the interface driver; libvirt's "no interface" error when it has none of that name."""
    try:
        return conn.interfaceLookupByName(name)
    except libvirtError as err:
        if not missing_driver(err):
            raise
    for iface in host_interfaces(conn):
        if iface.name() == name:
            return iface
    error = libvirtError(f"Interface not found: no interface with matching name '{name}'")
    error.err = (VIR_ERR_NO_INTERFACE, VIR_FROM_INTERFACE, str(error), VIR_ERR_ERROR, None, None, None, -1, -1)
    raise error
