"""The changes the Optimization page suggests, made to the definition of a VM's next start in one save."""
from django.utils.translation import gettext_noop
from lxml import etree

from vrtManager import util
from . import PERSISTENT_XML

# what Windows takes from every KVM host, and virt-install gives it
HYPERV = ("<hyperv mode='custom'><relaxed state='on'/><vapic state='on'/>"
          "<spinlocks state='on' retries='8191'/></hyperv>")
AGENT = "<channel type='unix'><target type='virtio' name='org.qemu.guest_agent.0'/></channel>"


def disk_of(tree, dev):
    found = tree.xpath("./devices/disk[target/@dev=$dev]", dev=dev)
    return found[0] if found else None


class FixesMixin:
    def volume_file(self, disk):
        """The file of the pool volume a disk (type volume) names, None when its pool keeps no files."""
        source = disk.find("source")
        pools = self.file_pools()
        if source is None or source.get("pool") not in pools:
            return None
        return pools[source.get("pool")][0].storageVolLookupByName(source.get("volume")).path()

    def apply_fixes(self, keys, seen):
        """Makes the changes named by keys (tuning.findings) to the definition seen, all or
        none. CD-ROM media is ejected after, from the running VM too."""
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
            target = None
            if kind in ("file", "bus"):
                target = disk_of(tree, name)
            elif kind == "nic":
                target = next(iter(tree.xpath("./devices/interface[mac/@address=$mac]", mac=name)), None)
            if kind in ("file", "bus", "nic") and target is None:
                raise util.OperationError(gettext_noop("The VM's settings changed meanwhile; review them again"))
            work.append((kind, target))
        for kind, target in work:
            getattr(self, f"_fix_{kind}")(tree, target)
        if work:
            self._defineXML(etree.tostring(tree).decode())
        for dev in eject:
            self.umount_iso(dev)

    def _fix_file(self, tree, disk):
        path = self.volume_file(disk)
        if path is None:
            raise util.OperationError(gettext_noop("The VM's settings changed meanwhile; review them again"))
        source = disk.find("source")
        for name in ("pool", "volume", "mode"):
            source.attrib.pop(name, None)
        source.set("file", path)
        disk.set("type", "file")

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
    def _fix_video(tree, _target):
        for model in tree.xpath("./devices/video/model[@type='cirrus']"):
            model.set("type", "vga")
            model.attrib.pop("vram", None)

    def _fix_crash(self, tree, _target):
        self._crash_action(tree, "restart")

    @staticmethod
    def _fix_agent(tree, _target):
        tree.find("devices").append(etree.fromstring(AGENT))
