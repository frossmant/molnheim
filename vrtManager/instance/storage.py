# Modified for Molnheim.
from django.utils.translation import gettext_noop
import os.path
import re
import string
import time
from libvirt import (
    VIR_DOMAIN_AFFECT_CONFIG,
    VIR_DOMAIN_AFFECT_LIVE,
    VIR_DOMAIN_PAUSED,
    VIR_DOMAIN_RUNNING,
    VIR_DOMAIN_SHUTOFF,
    VIR_DOMAIN_XML_SECURE,
    VIR_DOMAIN_XML_INACTIVE,
    VIR_ERR_NO_STORAGE_VOL,
    VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE,
    VIR_DOMAIN_BLOCK_COPY_TRANSIENT_JOB,
    VIR_DOMAIN_BLOCK_JOB_ABORT_PIVOT,
    VIR_DOMAIN_BLOCK_RESIZE_BYTES,
    VIR_STORAGE_VOL_FILE,
    libvirtError,
)
from xml.etree import ElementTree
from lxml import etree
from vrtManager import util
from . import PERSISTENT_XML


def source_name(source):
    """What a disk's <source> names: its file, its device, its pool and volume, or its name on the network."""
    if source is None:
        return None
    if source.get("volume"):
        return f"{source.get('pool')}/{source.get('volume')}"
    return source.get("file") or source.get("dev") or source.get("name")


class StorageMixin:
    def _set_cdrom_media(self, dev, path):
        """Insert path into, or with None eject, the CD-ROM or floppy drive dev.

        The live and the persistent definition are updated separately from
        their own device XML, so neither is rewritten from the other.
        """
        definitions = [
            ("running" if affect == VIR_DOMAIN_AFFECT_LIVE else "persistent", xml_flags, affect)
            for xml_flags, affect in self._definitions()
        ]
        devices = []
        for label, xml_flags, _ in definitions:
            tree = etree.fromstring(self._XMLDesc(xml_flags))
            found = tree.xpath("./devices/disk[@device='cdrom' or @device='floppy'][target/@dev=$dev]", dev=dev)
            if not found:
                missing = (gettext_noop("CD-ROM %(dev)s is not in the running definition") if label == "running"
                           else gettext_noop("CD-ROM %(dev)s is not in the persistent definition"))
                raise util.OperationError(missing, dev=dev)
            devices.append(found[0])
        for (label, _, affect), disk in zip(definitions, devices):
            for source in disk.findall("source"):
                disk.remove(source)
            if path:
                disk.set("type", "file")  # a host drive (type block) reads source/@dev only
                disk.insert(1, etree.Element("source", file=path))
            try:
                self.instance.updateDeviceFlags(etree.tostring(disk).decode(), affect)
            except libvirtError as err:
                if label == "persistent" and len(definitions) == 2:
                    raise util.OperationError(gettext_noop("Media of %(dev)s changed in the running VM only: %(err)s"), dev=dev, err=err) from err
                raise

    def iso_location(self, image):
        """(pool, path) of the ISO image of that name, in one of the active pools."""
        found = []
        for storage in self.get_storages(only_actives=True):
            stg = self.get_storage(storage)
            if image in stg.listVolumes():
                found.append((storage, stg.storageVolLookupByName(image).path()))
        if not found:
            raise util.OperationError(gettext_noop("ISO image %(image)s was not found"), image=image)
        if len(found) > 1:
            raise util.OperationError(gettext_noop("ISO image %(image)s is in more than one storage pool"), image=image)
        return found[0]

    def get_iso_path(self, image):
        return self.iso_location(image)[1]

    def iso_path_in(self, image, pool):
        """The path of the ISO image, which must still be the one of that pool (the one a caller claimed)."""
        found, path = self.iso_location(image)
        if found != pool:
            raise util.OperationError(gettext_noop("ISO image %(image)s is no longer in pool %(pool)s; choose it again"),
                                      image=image, pool=pool)
        return path

    def mount_iso(self, dev, image, pool=None):
        """Insert the ISO image; pool: the pool it must be in, when the caller claimed its volume there."""
        self._set_cdrom_media(dev, self.iso_path_in(image, pool) if pool else self.get_iso_path(image))

    def umount_iso(self, dev, image=None):
        self._set_cdrom_media(dev, None)

    def attach_disk(
        self,
        target_dev,
        source,
        source_info=None,
        pool_type="dir",
        target_bus="ide",
        disk_type="file",
        disk_device="disk",
        driver_name="qemu",
        format_type="raw",
        readonly=False,
        shareable=False,
        serial=None,
        cache_mode=None,
        io_mode=None,
        discard_mode=None,
        detect_zeroes_mode=None,
    ):
        # Every value below is interpolated into disk XML; escape them all so
        # a quote in a path, serial or option cannot inject XML.
        esc = util.xml_escape
        target_dev, source, target_bus = esc(target_dev), esc(source), esc(target_bus)
        disk_type, disk_device = esc(disk_type), esc(disk_device)
        driver_name, format_type = esc(driver_name), esc(format_type)
        serial = esc(serial)
        cache_mode, io_mode = esc(cache_mode), esc(io_mode)
        discard_mode, detect_zeroes_mode = esc(discard_mode), esc(detect_zeroes_mode)

        additionals = ""
        if (
            cache_mode is not None
            and cache_mode != "default"
            and disk_device != "cdrom"
        ):
            additionals += f"cache='{cache_mode}' "
        if io_mode is not None and io_mode != "default":
            additionals += f"io='{io_mode}' "
        if discard_mode is not None and discard_mode != "default":
            additionals += f"discard='{discard_mode}' "
        if detect_zeroes_mode is not None and detect_zeroes_mode != "default":
            additionals += f"detect_zeroes='{detect_zeroes_mode}' "

        # a USB CD-ROM is a CD drive on usb-bot only: usb-storage, which libvirt
        # takes where QEMU has no usb-bot (RHEL 9), shows the guest a hard disk
        usb_cd = " model='usb-bot'" if disk_device == "cdrom" and target_bus == "usb" else ""
        xml_disk = f"<disk type='{disk_type}' device='{disk_device}'{usb_cd}>"
        if disk_device == "cdrom":
            xml_disk += f"<driver name='{driver_name}' type='{format_type}'/>"
        elif disk_device == "disk":
            xml_disk += (
                f"<driver name='{driver_name}' type='{format_type}' {additionals}/>"
            )

        if disk_type == "file":
            xml_disk += f"<source file='{source}'/>"
        elif disk_type == "block":  # a volume of an LVM, disk or iSCSI pool
            xml_disk += f"<source dev='{source}'/>"
        elif disk_type == "network":
            if pool_type == "rbd":  # source_info: rbd_source_children of the pool
                xml_disk += f"<source protocol='rbd' name='{source}'>{source_info}</source>"
            else:
                raise Exception("Not implemented disk type")
        else:
            raise Exception("Not implemented disk type")

        xml_disk += f"<target dev='{target_dev}' bus='{target_bus}'/>"
        if readonly or disk_device == "cdrom":
            xml_disk += """<readonly/>"""
        if shareable:
            xml_disk += """<shareable/>"""
        if serial is not None and serial != "None" and serial != "":
            xml_disk += f"""<serial>{serial}</serial>"""
        xml_disk += """</disk>"""
        self._attach_device(xml_disk)

    def detach_disk(self, target_dev, *, cdrom_only=False):
        """Detach target_dev from each definition that has it, as that definition describes it."""
        found = False
        for xml_flags, affect in self._definitions():
            tree = etree.fromstring(self._XMLDesc(xml_flags))
            disks = tree.xpath("./devices/disk[target/@dev=$dev]", dev=target_dev)
            if disks and (not cdrom_only or disks[0].get("device") == "cdrom"):
                found = True
                self.instance.detachDeviceFlags(etree.tostring(disks[0]).decode(), affect)
        if not found:
            raise util.OperationError(gettext_noop("Disk %(target_dev)s is not in the VM's definition"), target_dev=target_dev)

    def detach_cdrom(self, target_dev):
        """Detach a CD-ROM drive. QEMU takes a SATA or IDE one off no running VM: that one leaves the
        definition of the next start only. True when the running VM keeps it until then."""
        drive = "./devices/disk[@device='cdrom'][target/@dev=$dev]"
        live = etree.fromstring(self._XMLDesc(0)).xpath(drive, dev=target_dev) if self.instance.isActive() else []
        if not live or live[0].find("target").get("bus") in ("scsi", "usb"):
            self.detach_disk(target_dev, cdrom_only=True)
            return False
        saved = etree.fromstring(self._XMLDesc(VIR_DOMAIN_XML_INACTIVE)).xpath(drive, dev=target_dev)
        if saved and self.instance.isPersistent():
            self.instance.detachDeviceFlags(etree.tostring(saved[0]).decode(), VIR_DOMAIN_AFFECT_CONFIG)
        return True

    def has_disk(self, target_dev):
        """True while the live or the persistent definition still has target_dev."""
        for flags in (0, VIR_DOMAIN_XML_INACTIVE):
            tree = etree.fromstring(self._XMLDesc(flags))
            if tree.xpath("./devices/disk/target[@dev=$dev]", dev=target_dev):
                return True
        return False

    def wait_disk_detached(self, target_dev, timeout=10):
        """A live detach completes only when the guest releases the disk."""
        deadline = time.monotonic() + timeout
        while self.has_disk(target_dev):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.5)
        return True

    @staticmethod
    def _change_bus(tree, disk, bus):
        """Puts a disk of tree on another bus, under a free device name of that bus."""
        target = disk.find("target")
        dev = target.get("dev")
        prefix = util.vol_dev_type(bus) or "sd"
        used = set(tree.xpath("./devices/disk/target/@dev")) - {dev}
        new_dev = dev if dev.startswith(prefix) else next(
            (prefix + letter for letter in string.ascii_lowercase if prefix + letter not in used),
            None,
        )
        if new_dev is None:
            raise ValueError("No available device name for the requested disk bus")
        target.set("dev", new_dev)
        target.set("bus", bus)
        for address in disk.findall("address"):
            disk.remove(address)

    def edit_disk(
        self,
        target_dev,
        source,
        readonly,
        shareable,
        target_bus,
        serial,
        format,
        cache_mode,
        io_mode,
        discard_mode,
        detect_zeroes_mode,
    ):
        """Edit the persistent disk in place and commit its domain XML once."""
        tree = etree.fromstring(
            self._XMLDesc(VIR_DOMAIN_XML_INACTIVE | VIR_DOMAIN_XML_SECURE)
        )
        matches = tree.xpath("./devices/disk/target[@dev=$dev]", dev=target_dev)
        if not matches:
            raise ValueError(f"Disk {target_dev} is not in the persistent configuration")
        target = matches[0]
        disk = target.getparent()

        if target.get("bus") != target_bus:
            self._change_bus(tree, disk, target_bus)

        driver = disk.find("driver")
        if driver is None:
            driver = etree.Element("driver", name="qemu")
            disk.insert(0, driver)
        if target_bus != "virtio":
            for key in ("queues", "queue_size", "iothread", "iommu", "ats", "packed", "page_per_vq"):
                driver.attrib.pop(key, None)
            for iothreads in driver.findall("iothreads"):
                driver.remove(iothreads)
            disk.attrib.pop("model", None)
        for key, value in (
            ("type", format), ("cache", cache_mode), ("io", io_mode),
            ("discard", discard_mode), ("detect_zeroes", detect_zeroes_mode),
        ):
            if value and value != "default":
                driver.set(key, value)
            else:
                driver.attrib.pop(key, None)

        if disk.get("type") == "file":
            source_el = disk.find("source")
            if source_el is None:
                source_el = etree.SubElement(disk, "source")
            source_el.set("file", source)

        for tag, enabled in (("readonly", readonly), ("shareable", shareable)):
            element = disk.find(tag)
            if enabled and element is None:
                etree.SubElement(disk, tag)
            elif not enabled and element is not None:
                disk.remove(element)
        serial_el = disk.find("serial")
        if serial and serial != "None":
            if serial_el is None:
                serial_el = etree.SubElement(disk, "serial")
            serial_el.text = serial
        elif serial_el is not None:
            disk.remove(serial_el)

        self._defineXML(etree.tostring(tree).decode())

    def resize_disk(self, disks):
        """Grow disks. QEMU holds the lock of a running domain's image files and
        grows them itself; other volumes are grown by the storage pool first,
        then QEMU is told the new size. A pool that cannot resize volumes (LVM
        for one) raises VIR_ERR_NO_SUPPORT before anything changes."""
        active = self.instance.isActive()
        for disk in disks:
            vol = self.get_volume_by_path(disk["path"])
            if not active or vol.info()[0] != VIR_STORAGE_VOL_FILE:
                vol.resize(disk["size_new"])
            if active:
                self.instance.blockResize(disk["path"], disk["size_new"], VIR_DOMAIN_BLOCK_RESIZE_BYTES)

    def refresh_iso_pools(self):
        """Refresh the active pools, so that an image copied to one by hand
        is listed by get_iso_media. A pool that fails does not stop the
        others; returns the errors, by pool name."""
        failed = {}
        for pool in self.wvm.listAllStoragePools(VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE):
            try:
                pool.refresh(0)
            except libvirtError as err:
                failed[pool.name()] = err
        return failed

    def get_iso_media(self):
        """The .iso volumes libvirt knows in the active pools; one copied in
        by hand is known after refresh_iso_pools."""
        iso = []
        for pool in self.wvm.listAllStoragePools(VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE):
            try:
                names = pool.listVolumes()
            except libvirtError:  # stopped or removed meanwhile
                continue
            iso.extend(name for name in names if name.lower().endswith(".iso"))
        return iso

    def disk_move_plan(self, dev, pool_name):
        """Where the disk dev of the VM goes in the pool pool_name of this
        host: {dev, named, path, dest, format, pool, volume, running}. Refused with
        the reason unless the VM is persistent, running, paused or shut off,
        without snapshots, a saved state or a block job; the disk a raw or
        qcow2 file, block device or volume of a storage pool, without a backing file, not read-only,
        shareable or encrypted, the same file in both definitions; a device or network disk (RBD, iSCSI)
        no pool has moves while the VM runs, as QEMU copies it then (volume None, never deleted); the pool
        one of disk files, another directory, without a file of that name."""
        dom = self.instance
        state = dom.info()[0]
        if not dom.isPersistent() or state not in (VIR_DOMAIN_RUNNING, VIR_DOMAIN_PAUSED, VIR_DOMAIN_SHUTOFF):
            raise util.OperationError(gettext_noop("A disk moves when its VM is defined and running, paused or shut off"))
        if dom.snapshotNum(0) or dom.hasManagedSaveImage(0) or self.get_snapshot_jobs():
            raise util.OperationError(gettext_noop("A disk of a VM with snapshots, a saved state or a running block job does not move"))
        # the running definition (the persistent one of a shut-off VM) first
        disks = [ElementTree.fromstring(xml).find(f"devices/disk/target[@dev='{dev}']/..")
                 for xml in (self._XMLDesc(0), self._XMLDesc(PERSISTENT_XML))]
        sources = [disk.find("source") if disk is not None else None for disk in disks]
        disk, source = disks[0], sources[0]
        at = disk.get("type") if disk is not None else None
        if at not in ("file", "block", "volume", "network") or disk.get("device") != "disk" or None in sources \
                or not source_name(source) or len({source_name(s) for s in sources}) != 1:
            raise util.OperationError(gettext_noop("%(dev)s is not a disk file of the VM, the same in its running and next start's definition"), dev=dev)
        driver = disk.find("driver")
        fmt = driver.get("type") if driver is not None else None
        if fmt not in ("raw", "qcow2") or disk.find("readonly") is not None or disk.find("shareable") is not None \
                or disk.find("encryption") is not None or source.find("encryption") is not None:
            raise util.OperationError(gettext_noop("%(dev)s does not move: only writable raw and qcow2 disks do"), dev=dev)
        path = named = source_name(source)
        try:
            if at == "volume":
                volume = self.get_storage(source.get("pool")).storageVolLookupByName(source.get("volume"))
                path = volume.path()
            else:
                volume = self.wvm.storageVolLookupByPath(path) if at != "network" else None
        except libvirtError as err:
            if err.get_error_code() != VIR_ERR_NO_STORAGE_VOL:
                raise
            if at != "block" or state != VIR_DOMAIN_RUNNING:
                raise util.OperationError(gettext_noop("%(dev)s does not move: no storage pool has %(path)s"), dev=dev, path=path) from err
            volume = None
        if volume is None and state != VIR_DOMAIN_RUNNING:
            raise util.OperationError(gettext_noop("%(dev)s moves only while the VM runs: QEMU reads it from the network"), dev=dev)
        if volume is not None and ElementTree.fromstring(volume.XMLDesc(0)).findtext("backingStore/path"):
            raise util.OperationError(gettext_noop("%(dev)s does not move: it has a backing file"), dev=dev)
        pools = self.file_pools()
        if pool_name not in pools:
            raise util.OperationError(gettext_noop("%(pool_name)s is not an active pool of disk files of this host"), pool_name=pool_name)
        pool, directory = pools[pool_name]
        if directory == os.path.dirname(path):
            raise util.OperationError(gettext_noop("%(dev)s is in pool %(pool_name)s already"), dev=dev, pool_name=pool_name)
        pool.refresh(0)
        name = os.path.basename(path)
        if at != "file" and not (at == "volume" and os.path.dirname(path) in {there for _pool, there in pools.values()}):  # a block device becomes a file: named as one, without the marks of a device path
            name = re.sub(r"[^A-Za-z0-9._-]", "-", name) + "." + fmt
        if self._find_volume(pool, name) is not None:
            raise util.OperationError(gettext_noop("Pool %(pool_name)s already has a file %(name)s"), pool_name=pool_name, name=name)
        return {"dev": dev, "named": named, "path": path, "dest": f"{directory}/{name}", "format": fmt, "pool": pool,
                "volume": volume, "running": state != VIR_DOMAIN_SHUTOFF}

    def move_disk(self, move):
        """Moves the disk as disk_move_plan planned it. A running or paused
        VM's is copied by a block job (TRANSIENT_JOB: the VM is persistent)
        into a file libvirt creates; at the pivot libvirt names the copy in
        both definitions. A shut-off VM's volume is copied into the pool and
        the copy named in the definition. The source file stays (see
        MoveDisk). A failed move deletes the copy it made, unless a
        definition names it; a file there before the copy began is never
        ours."""
        dom, dev, dest = self.instance, move["dev"], move["dest"]
        made = False
        try:
            if move["running"]:
                xml = (f"<disk type='file'><driver type='{move['format']}'/>"
                       f"<source file='{util.xml_escape(dest)}'/></disk>")
                dom.blockCopy(dev, xml, None, VIR_DOMAIN_BLOCK_COPY_TRANSIENT_JOB)
                made = True
                while True:  # mirrored once the copy caught up: cur == end
                    info = dom.blockJobInfo(dev, 0)
                    if not info:
                        raise util.OperationError(gettext_noop("The copy of %(dev)s ended before it was complete"), dev=dev)
                    if info["end"] and info["cur"] == info["end"]:
                        break
                    time.sleep(1)
                dom.blockJobAbort(dev, VIR_DOMAIN_BLOCK_JOB_ABORT_PIVOT)
                move["pool"].refresh(0)  # libvirt made the file past the pool: it lists it now
            else:
                move["pool"].createXMLFrom(
                    f"<volume><name>{util.xml_escape(os.path.basename(dest))}</name>"
                    f"<capacity>{move['volume'].info()[1]}</capacity>"
                    f"<target><format type='{move['format']}'/></target></volume>", move["volume"], 0)
                made = True
                tree = ElementTree.fromstring(self._XMLDesc(PERSISTENT_XML))
                disk = tree.find(f"devices/disk/target[@dev='{dev}']/..")
                disk.set("type", "file")
                for name in ("dev", "pool", "volume", "mode"):
                    disk.find("source").attrib.pop(name, None)
                disk.find("source").set("file", dest)
                self._defineXML(ElementTree.tostring(tree, encoding="unicode"))
        except libvirtError as error:
            if made:
                self.remove_disk_copy(move, error)
            raise

    def disk_named(self, dev):
        """What the running (if active) and next start's definitions name for dev (source_name)."""
        flags = [0, PERSISTENT_XML] if self.instance.isActive() else [PERSISTENT_XML]
        files = set()
        for flag in flags:
            disk = ElementTree.fromstring(self.instance.XMLDesc(flag)).find(f"devices/disk/target[@dev='{dev}']/..")
            source = disk.find("source") if disk is not None else None
            files.add(source_name(source))
        return files

    def remove_disk_copy(self, move, error):
        """Deletes the copy of a failed move once nothing uses it: no block
        job runs on the disk and no definition names it. Otherwise it stays,
        and the error says so."""
        dev, dest = move["dev"], move["dest"]
        try:
            if move["running"] and self.instance.blockJobInfo(dev, 0):
                self.instance.blockJobAbort(dev, 0)
            named = dest in self.disk_named(dev)
            if not named:
                move["pool"].refresh(0)
                copy = self._find_volume(move["pool"], os.path.basename(dest))
                if copy is not None:
                    copy.delete(0)
        except libvirtError as cleanup_error:
            raise util.OperationError(gettext_noop("%(error)s; remove %(dest)s if it is there: %(cleanup_error)s"), error=error, dest=dest, cleanup_error=cleanup_error) from error
        if named:
            raise util.OperationError(gettext_noop("%(error)s; the VM may use %(dest)s now: check its disk %(dev)s"), error=error, dest=dest, dev=dev) from error
