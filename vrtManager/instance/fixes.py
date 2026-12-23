"""The changes the Optimization page suggests, made to the definition of a VM's next start in one save."""
import math

from django.utils.translation import gettext_noop
from libvirt import VIR_DOMAIN_XML_SECURE
from lxml import etree

from vrtManager import util
from . import PERSISTENT_XML
from .keep import keep, restorable

# what Windows takes from every KVM host, and virt-install gives it
HYPERV = ("<hyperv mode='custom'><relaxed state='on'/><vapic state='on'/>"
          "<spinlocks state='on' retries='8191'/></hyperv>")
AGENT = "<channel type='unix'><target type='virtio' name='org.qemu.guest_agent.0'/></channel>"


def disk_of(tree, dev):
    found = tree.xpath("./devices/disk[target/@dev=$dev]", dev=dev)
    return found[0] if found else None


def vcpu_step(tree):
    """What the VM's vCPUs are a multiple of: its CPU topology without the cores, 1 without one."""
    topology = tree.find("cpu/topology")
    return 1 if topology is None else math.prod(
        int(topology.get(name, 1)) for name in ("sockets", "dies", "clusters", "threads"))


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
            target = (amounts or {}).get(key)
            if kind in ("file", "bus", "drop"):
                target = disk_of(tree, name)
            elif kind == "nic":
                target = next(iter(tree.xpath("./devices/interface[mac/@address=$mac]", mac=name)), None)
            if kind in ("file", "bus", "drop", "nic") and target is None:
                raise util.OperationError(gettext_noop("The VM's settings changed meanwhile; review them again"))
            work.append((kind, target))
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

    def _fix_bus(self, tree, disk):
        self._change_bus(tree, disk, "virtio")

    @staticmethod
    def _fix_nic(tree, iface):
        iface.find("model").set("type", "virtio")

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
        for model in tree.xpath("./devices/video/model[@type='cirrus']"):
            model.set("type", wanted or "vga")
            model.attrib.pop("vram", None)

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

    def _fix_crash(self, tree, _target):
        tree.find("on_crash").text = "destroy"

    @staticmethod
    def _fix_agent(tree, _target):
        tree.find("devices").append(etree.fromstring(AGENT))
