"""The changes the Optimization page suggests, made to the definition of a VM's next start in one save."""
import math
import re
from uuid import uuid4

from django.utils.translation import gettext_noop
from libvirt import VIR_DOMAIN_XML_SECURE
from lxml import etree

from vrtManager import util
from vrtManager.create import PCIE_ROOT_PORTS
from . import PERSISTENT_XML, RNG_DEVICE
from .keep import keep, restorable

# what Windows takes from every KVM host, and virt-install gives it
HYPERV = ("<hyperv mode='custom'><relaxed state='on'/><vapic state='on'/>"
          "<spinlocks state='on' retries='8191'/></hyperv>")
AGENT = "<channel type='unix'><target type='virtio' name='org.qemu.guest_agent.0'/></channel>"


def disk_of(tree, dev):
    found = tree.xpath("./devices/disk[target/@dev=$dev]", dev=dev)
    return found[0] if found else None


def shared_ports(tree, port):
    """The interfaces of the VM that Open vSwitch knows by this ID."""
    return tree.xpath("./devices/interface/virtualport[@type='openvswitch']/parameters[@interfaceid=$port]", port=port)


def q35_for(machine, machines):
    """The host's Q35 of the version of an i440FX machine type, else its newest; None when it has none."""
    same = machine.replace("pc-i440fx-", "pc-q35-")
    return same if same in machines and same != machine else "q35" if "q35" in machines else None


def vcpu_step(tree):
    """What the VM's vCPUs are a multiple of: its CPU topology without the cores, 1 without one."""
    topology = tree.find("cpu/topology")
    return 1 if topology is None else math.prod(
        int(topology.get(name, 1)) for name in ("sockets", "dies", "clusters", "threads"))


# the changes of a device to a value, which their _fix_ gets beside it
VALUED = ("bus", "nic", "cache", "discard", "io", "queues", "xml")
# where a rule may set a value: elements by name, the last one's text or an attribute of it
XML_PATH = re.compile(r"[A-Za-z_][\w.-]*(/[A-Za-z_][\w.-]*)*(/@[A-Za-z_][\w.-]*)?|@[A-Za-z_][\w.-]*")


def item_of(tree, each, name):
    """The device a rule looks at (instances.rules.Facts.items), the whole definition of each "vm"."""
    if each in ("disk", "drive"):
        return disk_of(tree, name)
    if each == "nic":
        return next(iter(tree.xpath("./devices/interface[mac/@address=$mac]", mac=name)), None)
    return tree.find("devices/video") if each == "video" else tree


class FixesMixin:
    def volume_file(self, disk):
        """The file of the pool volume a disk (type volume) names, None when its pool keeps no files."""
        source = disk.find("source")
        pools = self.file_pools()
        if source is None or source.get("pool") not in pools:
            return None
        return pools[source.get("pool")][0].storageVolLookupByName(source.get("volume")).path()

    def apply_fixes(self, keys, seen, amounts=None):
        """Makes the changes named by keys (tuning.findings) to the definition seen, all or
        none; amounts: {key: the vCPUs, the memory's MiB, or the video model}. Media is ejected after,
        from the running VM too."""
        xml = self._XMLDesc(PERSISTENT_XML)
        if xml != seen:
            raise util.OperationError(gettext_noop("The VM's settings changed meanwhile; review them again"))
        tree = etree.fromstring(xml)
        # looked up before anything changes: a new bus renames its disk
        work = []
        eject = []
        for key in keys:
            kind, _sep, name = key.partition(":")
            if kind == "eject":
                eject.append(name)
                continue
            target = value = (amounts or {}).get(key)
            if kind in ("file", "bus", "drop", "cache", "discard", "io"):
                target = disk_of(tree, name)
            elif kind == "port":
                target = shared_ports(tree, name)
            elif kind in ("nic", "queues"):
                target = next(iter(tree.xpath("./devices/interface[mac/@address=$mac]", mac=name)), None)
            elif kind == "video":
                target = (name or "cirrus", value)
            elif kind == "xml":
                each, item, path = name.split("|")
                target = (item_of(tree, each, item), path)
            if kind in ("file", "bus", "drop", "nic", "port", "cache", "discard", "io", "queues") and (target is None or target == []):
                raise util.OperationError(gettext_noop("The VM's settings changed meanwhile; review them again"))
            work.append((kind, (target, value) if kind in VALUED else target))
        for kind, target in work:
            getattr(self, f"_fix_{kind}")(tree, target)
        if work:
            self._defineXML(etree.tostring(tree).decode())
        for dev in eject:
            self.umount_iso(dev)

    def keep_running(self, keys, seen):
        """Saves the running VM's settings of the keys (keep.key_of) over those of the definition seen, all or none."""
        saved = self._XMLDesc(PERSISTENT_XML)
        if saved != seen:
            raise util.OperationError(gettext_noop("The VM's settings changed meanwhile; review them again"))
        xml, left = keep(self._XMLDesc(VIR_DOMAIN_XML_SECURE), saved, keys)
        if left:
            raise util.OperationError(gettext_noop("These running settings cannot be saved: %(names)s"),
                                      names=", ".join(key.rstrip(":").replace(":", " ") for key in left))
        self._defineXML(xml)

    def restore_settings(self, keys, older, seen):
        """Saves the settings of the keys as an older definition of the VM has them over those of the one seen, all or none."""
        saved = self._XMLDesc(PERSISTENT_XML)
        if saved != seen:
            raise util.OperationError(gettext_noop("The VM's settings changed meanwhile; review them again"))
        if any(key.startswith("disk:") for key in keys) and not restorable(older, saved):
            raise util.OperationError(gettext_noop("The VM's disks have changed since: they are not rolled back"))
        xml, left = keep(older, saved, keys, exact=True)
        if left:
            raise util.OperationError(gettext_noop("These settings cannot be rolled back: %(names)s"),
                                      names=", ".join(key.rstrip(":").replace(":", " ") for key in left))
        self._defineXML(xml)

    def _fix_file(self, tree, disk):
        path = self.volume_file(disk)
        if path is None:
            raise util.OperationError(gettext_noop("The VM's settings changed meanwhile; review them again"))
        source = disk.find("source")
        for name in ("pool", "volume", "mode"):
            source.attrib.pop(name, None)
        source.set("file", path)
        disk.set("type", "file")

    @staticmethod
    def _fix_drop(_tree, disk):
        disk.getparent().remove(disk)

    def _fix_bus(self, tree, target):
        self._change_bus(tree, target[0], target[1] or "virtio")

    @staticmethod
    def _fix_nic(_tree, target):
        iface, model = target
        if iface.find("model") is None:
            etree.SubElement(iface, "model")
        iface.find("model").set("type", model or "virtio")

    @staticmethod
    def _driver(device, name, value):
        """Sets an attribute of the device's driver; default takes it away."""
        driver = device.find("driver")
        if value == "default":
            if driver is not None:
                driver.attrib.pop(name, None)
            return
        if driver is None:
            driver = etree.Element("driver", **({"name": "qemu", "type": "raw"} if device.tag == "disk" else {}))
            device.insert(0, driver)
        driver.set(name, str(value))

    def _fix_cache(self, _tree, target):
        self._driver(target[0], "cache", target[1])

    def _fix_discard(self, _tree, target):
        self._driver(target[0], "discard", target[1])

    def _fix_io(self, _tree, target):
        self._driver(target[0], "io", target[1])

    def _fix_queues(self, _tree, target):
        self._driver(target[0], "queues", target[1])

    @staticmethod
    def _fix_rng(tree, _target):
        if tree.find("devices/rng") is None:
            tree.find("devices").append(etree.fromstring(RNG_DEVICE))

    @staticmethod
    def _fix_balloon(tree, model):
        devices = tree.find("devices")
        for balloon in devices.findall("memballoon"):
            devices.remove(balloon)
        etree.SubElement(devices, "memballoon", model=model)

    @staticmethod
    def _fix_xml(_tree, target):
        """Sets the value at a path below a device or the definition; the elements it lacks are made."""
        (element, path), value = target
        if element is None or not XML_PATH.fullmatch(path):
            raise util.OperationError(gettext_noop("The VM's settings changed meanwhile; review them again"))
        for part in path.split("/"):
            if part.startswith("@"):
                element.set(part[1:], value)
                return
            child = element.find(part)
            element = etree.SubElement(element, part) if child is None else child
        element.text = value

    @staticmethod
    def _fix_hyperv(tree, _target):
        features = tree.find("features")
        if features is None:
            features = etree.SubElement(tree, "features")
        if features.find("hyperv") is None:
            features.append(etree.fromstring(HYPERV))
        clock = tree.find("clock")
        if clock is None:
            clock = etree.SubElement(tree, "clock", offset="localtime")
        if clock.find("timer[@name='hypervclock']") is None:
            etree.SubElement(clock, "timer", name="hypervclock", present="yes")

    @staticmethod
    def _fix_video(tree, wanted):
        now, model_wanted = wanted
        for model in tree.xpath("./devices/video/model[@type=$now]", now=now):
            model.set("type", model_wanted or "vga")
            for name in ("vram", "ram", "vgamem", "vram64"):
                model.attrib.pop(name, None)

    def _fix_vcpu(self, tree, count):
        """All of count vCPUs on at the start. A CPU topology gets the cores that make them."""
        topology = tree.find("cpu/topology")
        if topology is not None:
            step = vcpu_step(tree)
            if count % step:
                raise util.OperationError(gettext_noop("The VM's CPU topology takes a multiple of %(count)s vCPUs"), count=step)
            topology.set("cores", str(count // step))
        vcpu = tree.find("vcpu")
        vcpu.text = str(count)
        vcpu.attrib.pop("current", None)
        hotplug = tree.find("vcpus")
        if hotplug is not None:
            tree.replace(hotplug, self._hotplug_vcpus(count))

    @staticmethod
    def _fix_memory(tree, mib):
        for name in ("memory", "currentMemory"):
            element = tree.find(name)
            if element is not None:
                element.set("unit", "KiB")
                element.text = str(mib * 1024)

    @staticmethod
    def _fix_features(tree, _target):
        """The CPU features the VM requires become wanted: it has them wherever the host does."""
        for feature in tree.xpath("./cpu/feature[@policy='require']"):
            feature.set("policy", "optional")

    def _fix_cpu(self, tree, choice):
        self._put_cpu(tree, choice)

    @staticmethod
    def _fix_port(_tree, ports):
        for parameters in ports:
            parameters.set("interfaceid", str(uuid4()))

    def _fix_q35(self, tree, machine):
        """The VM on the PCIe machine type. libvirt gives its devices their places on the new bus; what only
        the i440FX has, the IDE and the PIIX USB controllers, gets the Q35's."""
        tree.find("os/type").set("machine", machine)
        devices = tree.find("devices")
        for controller in devices.findall("controller"):
            if controller.get("type") in ("pci", "ide"):
                devices.remove(controller)
            elif controller.get("type") == "usb" and controller.get("model", "piix3-uhci").startswith("piix"):
                controller.set("model", "qemu-xhci")
                for name in ("ports", "vectors"):
                    controller.attrib.pop(name, None)
        for device in devices:  # its own place: a passed-through device's, on the host, is in its source
            for address in device.xpath("address[@type='pci']"):
                device.remove(address)
        for disk in devices.xpath("disk[target/@bus='ide']"):
            self._change_bus(tree, disk, "sata")
        etree.SubElement(devices, "controller", type="pci", model="pcie-root")
        for _port in range(PCIE_ROOT_PORTS):
            etree.SubElement(devices, "controller", type="pci", model="pcie-root-port")

    def _fix_crash(self, tree, action):
        self._crash_action(tree, action or "destroy")

    @staticmethod
    def _fix_listen(tree, _target):
        """Every console on the host itself alone; one on a libvirt network gets an address too."""
        for graphics in tree.findall("devices/graphics"):
            listens = graphics.findall("listen")
            if any(listen.get("type") in ("socket", "none") for listen in listens):
                continue
            for listen in listens:
                graphics.remove(listen)
            graphics.set("listen", "127.0.0.1")
            etree.SubElement(graphics, "listen", type="address", address="127.0.0.1")

    @staticmethod
    def _fix_agent(tree, _target):
        tree.find("devices").append(etree.fromstring(AGENT))
