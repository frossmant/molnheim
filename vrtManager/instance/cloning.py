# Modified for Molnheim.
from django.utils.translation import gettext_noop
import contextlib
import os.path
from libvirt import VIR_ERR_NO_STORAGE_VOL, VIR_DOMAIN_JOB_NONE, libvirtError
from lxml import etree
from vrtManager import util
from vrtManager.connection import NVRAM_DIR
from . import LIVE_CLONE_MIN_LIBVIRT, PERSISTENT_XML, logger, rewrite_for_new_vm


class CloningMixin:
    @staticmethod
    def fix_mac(mac):
        if ":" in mac:
            return mac
        # if mac does not contain ":", try to split into tuples and join with ":"
        n = 2
        mac_tuples = [mac[i : i + n] for i in range(0, len(mac), n)]
        return ":".join(mac_tuples)

    def _clone_definition(self, clone_data, uuid):
        """The VM's persistent definition renamed to the clone, with its UUID,
        title, description and MACs; returns it and the (source, dev) of each
        disk to copy. Disks without a source are dropped. Raises before
        anything is allocated."""
        if clone_data["name"] in self.get_instances():
            raise ValueError("An instance with the clone name already exists")

        tree = etree.fromstring(self._XMLDesc(PERSISTENT_XML))
        rewrite_for_new_vm(tree, clone_data, uuid)

        disks = []
        for disk in list(tree.findall("devices/disk")):
            if disk.get("device") != "disk":
                continue
            source = disk.find("source")
            if source is None or not any(source.get(key) for key in ("file", "dev", "name", "volume")):
                disk.getparent().remove(disk)
                continue
            supported = source.get("file") or source.get("dev") or (
                source.get("protocol") == "rbd" and source.get("name")
            )
            target = disk.find("target")
            dev = target.get("dev") if target is not None else None
            if not supported or not dev or not clone_data.get("disk-" + dev):
                raise ValueError("Cannot clone a disk without a supported source and destination")
            disks.append((source, dev))

        nvram = tree.find("os/nvram")
        if nvram is not None and nvram.get("type", "file") != "file":
            raise util.OperationError(gettext_noop("Cannot clone a VM whose NVRAM is not a file"))
        return tree, disks

    def _clone_volume_xml(self, name, capacity, vol_format, owner_uid, owner_gid):
        # compat and features are qcow2's: libvirt refuses them for another format
        qcow2 = "<compat>1.1</compat><features><lazy_refcounts/></features>" if vol_format == "qcow2" else ""
        return f"""<volume>
                      <name>{util.xml_escape(name)}</name>
                      <capacity>{capacity}</capacity>
                      <allocation>0</allocation>
                      <target>
                        <format type='{vol_format}'/>
                        <permissions>
                          <owner>{owner_uid}</owner>
                          <group>{owner_gid}</group>
                          <mode>0644</mode>
                          <label>virt_image_t</label>
                        </permissions>
                        {qcow2}
                      </target>
                    </volume>"""

    def define_clone(self, clone_data, uuid, paths, on_nvram=None):
        """Defines the clone with each copied disk's source set from paths
        ({dev: new path}) and its own copy of the VM's UEFI variables (NVRAM),
        whose path on_nvram is given once made. The NVRAM copy is removed if
        the definition fails. Returns the clone's UUID."""
        tree, disks = self._clone_definition(clone_data, uuid)
        for source, dev in disks:
            source.set("file" if source.get("file") else "dev" if source.get("dev") else "name", paths[dev])

        # the UEFI variables: a path as text, or a <source file=...> since libvirt 8.5
        nvram = tree.find("os/nvram")
        nvram_source = nvram.find("source") if nvram is not None else None
        nvram_path = None
        if nvram is not None:
            nvram_path = nvram_source.get("file") if nvram_source is not None else (nvram.text or "").strip()

        if not nvram_path:
            return self._defineXML(etree.tostring(tree).decode()).UUIDString()
        # the clone starts with the VM's UEFI variables: boot entries, enrolled keys
        if os.path.dirname(nvram_path) == NVRAM_DIR:
            pools = self._nvram_pool()
        else:  # a volume of a pool; libvirtError when no pool holds it
            pools = contextlib.nullcontext(self.get_volume_by_path(nvram_path).storagePoolLookupByVolume())
        with pools as pool:
            original = pool.storageVolLookupByName(os.path.basename(nvram_path))
            # same format, owner and mode as the original: the domain names the format,
            # and qemu may run without libvirt changing the file's owner
            target = etree.fromstring(original.XMLDesc(0)).find("target")
            volume = etree.Element("volume")
            etree.SubElement(volume, "name").text = clone_data["name"] + "_VARS" + os.path.splitext(nvram_path)[1]
            etree.SubElement(volume, "capacity").text = "0"
            copy_target = etree.SubElement(volume, "target")
            for tag in ("format", "permissions"):
                if target.find(tag) is not None:
                    copy_target.append(target.find(tag))
            copy = pool.createXMLFrom(etree.tostring(volume).decode(), original, 0)
            if on_nvram is not None:
                on_nvram(copy.path())
            if nvram_source is not None:
                nvram_source.set("file", copy.path())
            else:
                nvram.text = copy.path()
            try:
                return self._defineXML(etree.tostring(tree).decode()).UUIDString()
            except Exception as err:
                try:
                    copy.delete(0)
                except libvirtError:
                    raise util.OperationError(
                        gettext_noop("Clone failed (%(err)s); remove these copies by hand: %(path)s"), err=err, path=copy.path()
                    ) from err
                raise

    def clone_instance(self, clone_data, uuid, on_nvram=None):
        """Copy a shut-off VM, with its disks and UEFI variables (NVRAM; see
        define_clone for on_nvram). Inputs are checked before anything is
        allocated, and on failure only the volumes this call created are
        removed. Returns the clone's UUID."""
        if self.get_status() != 5:
            # A running guest keeps writing while its disks are copied.
            raise util.OperationError(gettext_noop("Shut the VM down before cloning it"))
        _, disks = self._clone_definition(clone_data, uuid)

        paths = {}  # dev: path of its copy
        created = []  # paths of volumes this call created
        try:
            for source, dev in disks:
                vol = self.get_volume_by_path(source.get("file") or source.get("dev") or source.get("name"))
                storage = self.get_wvmStorage(vol.storagePoolLookupByVolume().name())
                paths[dev] = storage.clone_volume(
                    vol,
                    clone_data["disk-" + dev],
                    metadata=bool(clone_data.get("meta-" + dev)),
                    disk_owner_uid=clone_data["disk_owner_uid"],
                    disk_owner_gid=clone_data["disk_owner_gid"],
                )
                created.append(paths[dev])

            return self.define_clone(clone_data, uuid, paths, on_nvram)
        except Exception as err:
            leftovers = []
            for path in reversed(created):
                try:
                    self.get_volume_by_path(path).delete(0)
                except libvirtError:
                    leftovers.append(path)
            if leftovers:
                raise util.OperationError(gettext_noop("Clone failed (%(err)s); remove these copies by hand: %(leftovers)s"), err=err, leftovers=', '.join(leftovers)) from err
            raise

    def running_capacity(self, dev, capacity):
        """The virtual size of disk dev as the running VM's QEMU has it (virDomainGetBlockInfo):
        a copy of the running disk must be exactly that size, or QEMU refuses it ("Source and
        target image have different sizes"). The storage pool's size (capacity) can differ: a
        disk resized without a pool refresh, or a raw disk whose first bytes still hold an old
        qcow2 header, which the pool reads. capacity when the VM does not run or QEMU cannot tell."""
        if not self.instance.isActive():
            return capacity
        try:
            running = self.instance.blockInfo(dev, 0)[0]
        except libvirtError:
            return capacity
        if not isinstance(running, int) or running <= 0:
            return capacity
        if running != capacity:
            logger.warning("%s disk %s: the storage pool says %d bytes, the running disk is %d: copied at %d",
                           self.instance.name(), dev, capacity, running, running)
        return running

    def live_clone_targets(self, clone_data, free_percent=10, free_min_gib=1):
        """Refuses a live clone that cannot work, before anything is
        allocated; returns the new volume of each copied disk, in disk order:
        in the source volume's pool, at its virtual capacity and format. Each
        pool keeps the copies plus free_percent of them, at least
        free_min_gib GiB, free (the snapshots' rule); checked only, nothing
        is reserved."""
        if self.wvm.getLibVersion() < LIVE_CLONE_MIN_LIBVIRT:
            raise util.OperationError(gettext_noop("Live clone needs libvirt 11.10 or later; shut the VM down to clone it"))
        tree, disks = self._clone_definition(clone_data, "")
        if tree.find("devices/tpm") is not None:
            raise util.OperationError(gettext_noop("A VM with a TPM is cloned only shut down"))
        for source, dev in disks:
            if not source.get("file"):
                raise util.OperationError(gettext_noop("Disk %(dev)s is not a local file; shut the VM down to clone it"), dev=dev)
            if source.getparent().find("shareable") is not None:
                raise util.OperationError(gettext_noop("Disk %(dev)s is shareable; shut the VM down to clone it"), dev=dev)
        # the backup copies the running disks: one the next start changes would give the clone the wrong data
        live = etree.fromstring(self._XMLDesc(0))
        for source, dev in disks:
            if live.xpath("devices/disk[target/@dev=$dev]/source/@file", dev=dev) != [source.get("file")]:
                raise util.OperationError(gettext_noop("Disk %(dev)s changes at the next start; shut the VM down to clone it"), dev=dev)
        if self.instance.jobInfo()[0] != VIR_DOMAIN_JOB_NONE:
            raise util.OperationError(gettext_noop("Another job is running on the VM; clone it when that ends"))

        targets, pools, copied = [], {}, {}
        for source, dev in disks:
            vol = self.get_volume_by_path(source.get("file"))
            pool = vol.storagePoolLookupByVolume()
            name = clone_data["disk-" + dev]
            self._refuse_taken(pool, name)
            capacity = self.running_capacity(dev, vol.info()[1])
            pools[pool.name()] = pool
            copied[pool.name()] = copied.get(pool.name(), 0) + capacity
            targets.append(
                {
                    "dev": dev,
                    "pool": pool.name(),
                    "name": name,
                    "path": os.path.join(util.get_xml_path(pool.XMLDesc(0), "/pool/target/path"), name),
                    "capacity": capacity,
                    "format": util.get_xml_path(vol.XMLDesc(0), "/volume/target/format/@type"),
                }
            )
        for name, size in copied.items():
            needed = size + max(size * free_percent / 100, free_min_gib * 1024**3)
            free = pools[name].info()[3]
            if free < needed:
                raise util.OperationError(gettext_noop(
                    "Storage pool %(pool)s has %(free).1f GiB free; the clone needs %(size).1f GiB (the copied disks, "
                    "plus %(percent)g%% of them, at least %(minimum)g GiB)"),
                    pool=name, free=free / 1024**3, size=needed / 1024**3, percent=free_percent, minimum=free_min_gib)
        return targets

    @staticmethod
    def _refuse_taken(pool, name):
        """A copy never takes a volume's name in its pool: libvirt would
        refuse it only after the clone began. The pool is refreshed first,
        so its free space is current too."""
        pool.refresh(0)
        try:
            pool.storageVolLookupByName(name)
        except libvirtError as err:
            if err.get_error_code() != VIR_ERR_NO_STORAGE_VOL:
                raise
        else:
            raise util.OperationError(gettext_noop("Volume %(name)s already exists in storage pool %(pool)s"),
                                      name=name, pool=pool.name())

    def check_clone_volumes(self, clone_data):
        """Refuses a shut-off clone whose copy of a disk would take a name its
        pool has already, before anything is allocated (see clone_instance)."""
        _tree, disks = self._clone_definition(clone_data, "")
        for source, dev in disks:
            vol = self.get_volume_by_path(source.get("file") or source.get("dev") or source.get("name"))
            self._refuse_taken(vol.storagePoolLookupByVolume(), clone_data["disk-" + dev])

    def create_clone_target(self, target, owner_uid, owner_gid):
        """An empty volume for a copied disk, with target["backing"] (a file
        name in the same pool) as its backing file when given; libvirt
        refuses one that exists. Returns its path."""
        pool = self.wvm.storagePoolLookupByName(target["pool"])
        xml = self._clone_volume_xml(target["name"], target["capacity"], target["format"], owner_uid, owner_gid)
        if target.get("backing"):  # an incremental backup's: the file of the backup it builds on, in its directory
            tree = etree.fromstring(xml)
            store = etree.SubElement(tree, "backingStore")
            etree.SubElement(store, "path").text = target["backing"]
            etree.SubElement(store, "format", type="qcow2")
            xml = etree.tostring(tree).decode()
        return pool.createXML(xml, 0).path()
