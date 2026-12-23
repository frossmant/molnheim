"""What a running VM has that its saved definition does not, or has otherwise: what its next start changes.

libvirt's two XMLs of a running VM always differ: the running one also has ids, aliases, the ports and
addresses it was given, and its CPU written out. So the settings are compared one by one, and what libvirt
fills in for the running VM alone is left out."""

from collections import Counter

from lxml import etree

CPU_FROM_HOST = ("host-model", "maximum")
# the devices told by how many of each kind there are: they have no name in both definitions
COUNTED = ("sound", "tpm", "rng", "watchdog", "panic", "vsock", "shmem", "iommu", "redirdev", "smartcard")
DISK_DRIVER = ("type", "cache", "io", "discard", "iothread", "queues")
HYPERV_OFF = ("off", None)


def _mib(tree):
    node = tree.find("memory")
    if node is None or not node.text:
        return None
    # libvirt writes KiB; another unit only comes from a hand-made XML
    return f"{int(node.text) // 1024} MiB" if node.get("unit", "KiB") == "KiB" else f"{node.text} {node.get('unit')}"


def _vcpus(tree):
    node = tree.find("vcpu")
    if node is None or not node.text:
        return None
    most = node.text.strip()
    return f"{node.get('current', most)} / {most}"


def _topology(tree):
    node = tree.find("cpu/topology")
    return None if node is None else " × ".join(
        node.get(key, "1") for key in ("sockets", "dies", "clusters", "cores", "threads") if key not in ("dies", "clusters")
        or node.get(key, "1") != "1")


def _cpu(running, saved, exact):
    """The CPU models, or None for both where the running one is only the host's written out."""
    now, later = running.find("cpu"), saved.find("cpu")
    if exact:  # two saved definitions
        return tuple(None if node is None or not (node.findtext("model") or node.get("mode"))
                     else node.findtext("model") or node.get("mode") for node in (now, later))
    if now is None or later is None or later.get("mode") in CPU_FROM_HOST and now.get("mode") != "host-passthrough":
        return None, None

    def name(node):
        return node.findtext("model") or node.get("mode")

    return name(now), name(later)


def _firmware(tree):
    loader = tree.find("os/loader")
    return "BIOS" if loader is None or loader.get("type") != "pflash" else (loader.text or "UEFI").rpartition("/")[2]


def _firmwares(running, saved):
    # an older libvirt picks the file of <os firmware="efi"> at the start alone
    if saved.find("os/loader") is None and saved.xpath("string(os/@firmware)"):
        return None, None
    return _firmware(running), _firmware(saved)


def _boot(tree):
    order = [node.get("dev") for node in tree.findall("os/boot")]
    if not order:
        rows = [(int(node.find("boot").get("order")), device_name(node)) for node in tree.xpath("devices/*[boot/@order]")]
        order = [name for _order, name in sorted(rows)]
    return ", ".join(filter(None, order)) or None


def device_name(node):
    for path, key in (("target", "dev"), ("mac", "address")):
        found = node.find(path)
        # the running VM's network card has a target of its own (vnet0)
        if found is not None and found.get(key) and (node.tag == "disk") == (path == "target"):
            return found.get(key)
    return node.tag


def _hyperv(tree):
    node = tree.find("features/hyperv")
    if node is None:
        return None
    if node.get("mode", "custom") != "custom":
        return node.get("mode")
    return ", ".join(sorted(child.tag for child in node if child.get("state") not in HYPERV_OFF)) or None


def _attributes(node, path, keys):
    found = node.find(path)
    return {key: found.get(key) for key in keys if found.get(key)} if found is not None else {}


def source_of(node):
    """The file, volume or device a disk is on."""
    source = node.find("source")
    if source is None:
        return None
    if source.get("pool"):
        return f"{source.get('pool')}/{source.get('volume')}"
    return next((source.get(key) for key in ("file", "dev", "name", "dir") if source.get(key)), None)


def _disk(node):
    driver = _attributes(node, "driver", DISK_DRIVER)
    target = node.find("target")
    words = [source_of(node) or "", target.get("bus") or "", *(f"{key}={driver[key]}" for key in DISK_DRIVER if key in driver)]
    if node.get("device") == "cdrom" and not words[0]:
        words = ["", target.get("bus") or ""]  # an empty drive keeps the driver of the media it had, or not
    if node.find("readonly") is not None and node.get("device") not in ("cdrom", "floppy"):
        words.append("readonly")
    return " · ".join(filter(None, words))


def _nic(node, like=None):
    """A network card in words. *like* is the saved one: a running card on a network also has what the network gave it."""
    source = node.find("source")
    source = {} if source is None else source.attrib
    network = source.get("network")
    given = network or (like is not None and like.get("type") == "network")
    where = network or source.get("bridge") or source.get("dev") or (None if given else node.get("type"))
    model, link = node.find("model"), node.find("link")
    words = [where, source.get("portgroup"), None if model is None else model.get("type"),
             "link down" if link is not None and link.get("state") == "down" else None,
             *(f"filter {rule.get('filter')}" for rule in node.findall("filterref"))]
    if not given:
        words += [f"VLAN {tag.get('id')}" for tag in node.findall("vlan/tag")]
    return " · ".join(filter(None, words))


def _named(tree, tag, key_path):
    rows = {}
    for node in tree.findall(f"devices/{tag}"):
        key = node.xpath(f"string({key_path})")
        if key:
            rows[key.lower()] = node
    return rows


def hostdev_names(node):
    """The names a device of the host goes by: a running VM's USB device has an address too."""
    address, vendor = node.find("source/address"), node.find("source/vendor")
    names = set()
    if vendor is not None:
        names.add(f"USB {vendor.get('id')}:{node.find('source/product').get('id')}")
    if address is not None:
        if address.get("uuid"):
            names.add(address.get("uuid"))
        elif address.get("bus") and address.get("device") and not address.get("slot"):
            names.add(f"USB {address.get('bus')}.{address.get('device')}")
        else:
            names.add("PCI " + ":".join((address.get(key) or "").removeprefix("0x") for key in ("domain", "bus", "slot", "function")))
    return names or {node.get("type", "hostdev")}


def _hostdevs(tree):
    return [hostdev_names(node) for node in tree.findall("devices/hostdev")]


def _pair_hostdevs(running, saved):
    left = _hostdevs(running)
    for names in _hostdevs(saved):
        match = next((other for other in left if names & other), None)
        if match is None:
            yield "hostdev", min(names), None, "+"
        else:
            left.remove(match)
    for names in left:
        # by vendor and product where it has them: its address changes
        yield "hostdev", max(names, key=lambda name: (":" in name, name)), "+", None


def _graphics(tree):
    return {node.get("type"): node for node in tree.findall("devices/graphics")}


def _screen(node, like):
    """How a console listens. What the host fills in for a running one (a port, its default address) is not told."""
    words = [node.get("keymap")]
    if node.get("autoport") == "no" and like.get("autoport") == "no":
        words.append(node.get("port"))
    if node.get("autoport") != like.get("autoport"):
        words.append(node.get("port") if node.get("autoport") == "no" else "autoport")
    if node.get("listen") and like.get("listen"):
        words.append(node.get("listen"))
    return " · ".join(filter(None, words))


def _channels(tree):
    return {node.get("name") for node in tree.findall("devices/channel/target") if node.get("name")}


def counted_as(node):
    """The name of a device told by how many there are (COUNTED), or None."""
    return " ".join(filter(None, (node.tag, node.get("model") or node.get("type")))) if node.tag in COUNTED else None


def _counted(tree):
    return Counter(counted_as(node) for tag in COUNTED for node in tree.findall(f"devices/{tag}"))


def _devices(running, saved):
    for kind, tag, key in (("disk", "disk", "target/@dev"), ("nic", "interface", "mac/@address")):
        now, later = _named(running, tag, key), _named(saved, tag, key)
        for name in sorted(now.keys() | later.keys()):
            old, new = now.get(name), later.get(name)
            if kind == "disk":
                texts = [None if node is None else _disk(node) for node in (old, new)]
            else:
                # a card that a network of host devices gave runs as the device: which network is not told
                if old is not None and new is not None and old.get("type") == "hostdev" != new.get("type"):
                    continue
                texts = [None if node is None else _nic(node, new) for node in (old, new)]
            yield kind, name, *texts
    yield from _pair_hostdevs(running, saved)
    now, later = _graphics(running), _graphics(saved)
    for name in sorted(now.keys() | later.keys()):
        old, new = now.get(name), later.get(name)
        if old is None or new is None:
            yield "graphics", name, *("+" if node is not None else None for node in (old, new))
        else:
            yield "graphics", name, _screen(old, new), _screen(new, old)
    now, later = _channels(running), _channels(saved)
    for name in sorted(now ^ later):
        yield "channel", name, *("+" if name in names else None for names in (now, later))
    now, later = _counted(running), _counted(saved)
    for name in sorted(now.keys() | later.keys()):
        counts = now[name], later[name]
        yield "device", name, *(None if not n else "+" if max(counts) == 1 else str(n) for n in counts)


def _settings(running, saved, exact):
    yield "memory", "", _mib(running), _mib(saved)
    yield "vcpus", "", _vcpus(running), _vcpus(saved)
    yield "cpu", "", *_cpu(running, saved, exact)
    yield "topology", "", _topology(running), _topology(saved)
    yield "machine", "", *(tree.xpath("string(os/type/@machine)") for tree in (running, saved))
    yield "firmware", "", *_firmwares(running, saved)
    yield "boot", "", _boot(running), _boot(saved)
    yield "hyperv", "", _hyperv(running), _hyperv(saved)
    yield "clock", "", *(tree.xpath("string(clock/@offset)") for tree in (running, saved))
    for name in ("on_poweroff", "on_reboot", "on_crash"):
        yield "event", name, running.findtext(name), saved.findtext(name)
    yield "video", "", *(", ".join(tree.xpath("devices/video/model/@type")) for tree in (running, saved))
    yield from _devices(running, saved)


def is_running(xml):
    """Whether the XML is a running (or paused) VM's: libvirt gives it an id."""
    return etree.fromstring(xml).get("id") is not None


def drift(running, saved, exact=False):
    """[(kind, name, what the running VM has, what its next start gives it)], from the VM's two XMLs. None or ""
    is nothing, and "+" is there. exact: both are saved definitions, an older one and this one."""
    if running == saved:
        return []
    running, saved = etree.fromstring(running), etree.fromstring(saved)
    return [row for row in _settings(running, saved, exact) if (row[2] or None) != (row[3] or None)]
