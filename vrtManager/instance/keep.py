"""Keeps settings of the running VM: writes them over the saved ones that differ (drift), so its next start has them too.

The running VM's XML is not saved as it is: libvirt has written the host's CPU, its ports and its own names into it, and
what drift does not compare could be lost unseen. Each chosen setting is put into the saved definition instead."""

from copy import deepcopy

from lxml import etree

from .drift import counted_as, drift, hostdev_names, source_of

# what a running device has of its start alone
STARTED = ("alias", "backingStore", "mirror")
CPU_KEEPS = ("topology", "numa", "cache")


def key_of(row):
    return f"{row[0]}:{row[1]}"


def _put(parent, path, node):
    """Puts a copy of the node, or nothing when it is None, in the place of the one at the path."""
    old = parent.find(path)
    if node is None:
        if old is not None:
            parent.remove(old)
        return
    node = deepcopy(node)
    if old is not None:
        parent.replace(old, node)
    else:
        parent.append(node)


def _section(tree, name):
    found = tree.find(name)
    return etree.SubElement(tree, name) if found is None else found


def _address(node):
    found = node.find("address")
    return None if found is None else tuple(sorted(found.attrib.items()))


def _clean(node, like=None):
    """A running device as a definition has it; *like* is the saved one it takes the place of."""
    node = deepcopy(node)
    for tag in STARTED:
        for child in node.findall(tag):
            if tag != "alias" or not child.get("name", "").startswith("ua-"):
                node.remove(child)
    source = node.find("source")
    if node.tag == "disk" and source is not None:
        source.attrib.pop("index", None)
    elif node.tag == "interface":
        target = node.find("target")
        if target is not None and target.get("dev", "").startswith(("vnet", "macvtap", "macvlan")):
            node.remove(target)
        if source is not None and source.get("network"):
            # it runs as the bridge its network gave it, with that network's VLAN
            node.set("type", "network")
            for name in set(source.attrib) - {"network", "portgroup"}:
                del source.attrib[name]
            for tag in ("vlan", "virtualport"):
                if like is None or like.find(tag) is None:
                    _put(node, tag, None)
    elif node.tag == "hostdev" and source is not None and source.find("vendor") is not None:
        _put(source, "address", None)
    elif node.tag == "graphics" and node.get("autoport") == "yes":
        for name in ("port", "tlsPort", "websocket"):
            node.attrib.pop(name, None)
    elif node.tag == "channel":
        node.find("target").attrib.pop("state", None)
        # a socket libvirt made for this run
        if node.get("type") == "unix" and source is not None and "/channel/" in source.get("path", ""):
            node.remove(source)
    if node.tag == "graphics" and like is not None:
        # a version of the history has no passwords: the console keeps the one it has
        for name in ("passwd", "passwdValidTo"):
            if like.get(name) and not node.get(name):
                node.set(name, like.get(name))
    # the order it boots in is a setting of its own
    _put(node, "boot", None if like is None else like.find("boot"))
    return node


class Keeper:
    def __init__(self, running, saved):
        self.running, self.saved = etree.fromstring(running), etree.fromstring(saved)
        self.now, self.later = self.running.find("devices"), self.saved.find("devices")

    def device(self, matches):
        """Gives the saved VM the running devices that match, in the places of its own."""
        old = [node for node in self.later if isinstance(node.tag, str) and matches(node)]
        new = [node for node in self.now if isinstance(node.tag, str) and matches(node)]
        taken = {_address(node) for node in self.later if node not in old} - {None}
        for index, node in enumerate(new):
            like = old[index] if index < len(old) else None
            node = _clean(node, like)
            if _address(node) in taken:
                _put(node, "address", None)  # libvirt finds it a free one
            if like is None:
                self.later.append(node)
            else:
                self.later.replace(like, node)
        for node in old[len(new):]:
            self.later.remove(node)

    def memory(self, _name):
        # after one another, as libvirt adds up the cells and the modules
        for path in ("memory", "currentMemory", "maxMemory"):
            _put(self.saved, path, self.running.find(path))
        cells = self.running.find("cpu/numa")
        if cells is not None or self.saved.find("cpu/numa") is not None:
            _put(_section(self.saved, "cpu"), "numa", cells)
        self.device(lambda node: node.tag == "memory")

    def vcpus(self, _name):
        for path in ("vcpu", "vcpus"):
            _put(self.saved, path, self.running.find(path))

    def cpu(self, _name):
        old, new = _section(self.saved, "cpu"), deepcopy(self.running.find("cpu"))
        if new is None:
            new = etree.Element("cpu")
        for tag in CPU_KEEPS:
            _put(new, tag, old.find(tag))
        if new.get("check") == "full":  # of the running one: it would refuse a start after a QEMU update
            new.set("check", "partial")
        self.saved.replace(old, new)

    def topology(self, _name):
        _put(_section(self.saved, "cpu"), "topology", self.running.find("cpu/topology"))

    def machine(self, _name):
        self.saved.find("os/type").set("machine", self.running.find("os/type").get("machine"))

    def firmware(self, _name):
        system = self.saved.find("os")
        system.attrib.pop("firmware", None)
        _put(system, "firmware", None)
        for path in ("loader", "nvram"):
            _put(system, path, self.running.find(f"os/{path}"))

    def boot(self, _name):
        system = self.saved.find("os")
        for node in system.findall("boot"):
            system.remove(node)
        for node in self.saved.xpath("devices/*/boot"):
            node.getparent().remove(node)
        for node in self.running.findall("os/boot"):
            system.append(deepcopy(node))
        for tag, key in (("disk", "target/@dev"), ("interface", "mac/@address")):
            for node in self.now.xpath(f"{tag}[boot/@order]"):
                name = node.xpath(f"string({key})")
                for same in self.later.xpath(f"{tag}[{key}=$name]", name=name):
                    same.append(deepcopy(node.find("boot")))

    def hyperv(self, _name):
        _put(_section(self.saved, "features"), "hyperv", self.running.find("features/hyperv"))

    def clock(self, _name):
        _put(self.saved, "clock", self.running.find("clock"))

    def event(self, name):
        _put(self.saved, name, self.running.find(name))

    def video(self, _name):
        self.device(lambda node: node.tag == "video")

    def disk(self, name):
        self.device(lambda node: node.tag == "disk" and node.find("target").get("dev").lower() == name)

    def nic(self, name):
        self.device(lambda node: node.tag == "interface" and node.xpath("string(mac/@address)").lower() == name)

    def hostdev(self, name):
        self.device(lambda node: node.tag == "hostdev" and name in hostdev_names(node))

    def graphics(self, name):
        self.device(lambda node: node.tag == "graphics" and node.get("type") == name)

    def channel(self, name):
        self.device(lambda node: node.tag == "channel" and node.find("target").get("name") == name)

    def counted(self, name):
        self.device(lambda node: counted_as(node) == name)


def disk_files(xml):
    """What the disks of the definition are on, CD-ROM and floppy drives aside."""
    return {source_of(node) for node in etree.fromstring(xml).findall("devices/disk") if node.get("device", "disk") in ("disk", "lun")}


def restorable(older, saved):
    """Whether the disks of an older definition may come back: only the same files under other names or buses. A
    disk added, moved, snapshot or deleted since is left as it is: the older file may be gone, or another's base."""
    return disk_files(older) == disk_files(saved)


def keep(running, saved, keys, exact=False):
    """(the saved XML with the running VM's settings of the keys (key_of), those of them it would still not have)."""
    keeper = Keeper(running, saved)
    # the boot order last: it is of the devices the others bring
    for key in sorted(keys, key=lambda key: key.startswith("boot:")):
        kind, _sep, name = key.partition(":")
        getattr(keeper, "counted" if kind == "device" else kind)(name)
    xml = etree.tostring(keeper.saved).decode()
    return xml, sorted(set(keys) & {key_of(row) for row in drift(running, xml, exact)})
