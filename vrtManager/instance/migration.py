# Modified for Molnheim.
from django.utils.translation import gettext_noop
import contextlib
import os.path
from libvirt import (
    VIR_CPU_COMPARE_IDENTICAL,
    VIR_CPU_COMPARE_INCOMPATIBLE,
    VIR_CPU_COMPARE_SUPERSET,
    VIR_DOMAIN_START_PAUSED,
    VIR_DOMAIN_XML_SECURE,
    VIR_DOMAIN_XML_INACTIVE,
    VIR_DOMAIN_XML_MIGRATABLE,
    VIR_DOMAIN_UNDEFINE_CHECKPOINTS_METADATA,
    VIR_DOMAIN_UNDEFINE_KEEP_NVRAM,
    VIR_ERR_CONFIG_UNSUPPORTED,
    VIR_ERR_INTERNAL_ERROR,
    VIR_ERR_INVALID_ARG,
    VIR_ERR_NO_SUPPORT,
    VIR_ERR_OPERATION_FAILED,
    VIR_ERR_OPERATION_UNSUPPORTED,
    VIR_ERR_SYSTEM_ERROR,
    VIR_ERR_NO_DOMAIN,
    VIR_ERR_NO_STORAGE_POOL,
    VIR_ERR_NO_STORAGE_VOL,
    VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE,
    VIR_MIGRATE_AUTO_CONVERGE,
    VIR_MIGRATE_COMPRESSED,
    VIR_MIGRATE_TLS,
    VIR_MIGRATE_LIVE,
    VIR_MIGRATE_NON_SHARED_DISK,
    VIR_MIGRATE_OFFLINE,
    VIR_MIGRATE_PARAM_DEST_XML,
    VIR_MIGRATE_PARAM_MIGRATE_DISKS,
    VIR_MIGRATE_PARAM_PERSIST_XML,
    VIR_MIGRATE_PARAM_URI,
    VIR_MIGRATE_PARAM_BANDWIDTH,
    VIR_MIGRATE_PERSIST_DEST,
    VIR_MIGRATE_UNDEFINE_SOURCE,
    VIR_MIGRATE_UNSAFE,
    libvirtError,
)
from xml.etree import ElementTree
from lxml import etree
from vrtManager import util
from vrtManager.connection import NVRAM_DIR
from vrtManager.nwfilters import filter_rules
from vrtManager.network import migration_requirements, network_differences, network_profile
from vrtManager.virtsecrets import REF_USAGE_TYPES
from . import HOST_DEVICES, file_disks


def refuse_unmovable(dom, state, definitions):
    """Refuses (OperationError) a VM that migrates nowhere: dom in state, with definitions its XML now
    and at its next start."""
    # libvirt keeps snapshot metadata on the source host: shared disks do
    # not carry it to the destination.
    if dom.snapshotNum(0):
        raise util.OperationError(gettext_noop("A VM with snapshots cannot be migrated"))
    # a shut-off VM moves as its definition or started paused: either loses the saved memory
    if state == 5 and dom.hasManagedSaveImage(0):
        raise util.OperationError(gettext_noop("A VM with a saved state cannot be migrated"))
    # a host device is of the source host: the destination may have none, or another one
    if any(etree.fromstring(xml).xpath(HOST_DEVICES) for xml in definitions):
        raise util.OperationError(gettext_noop("A VM with host devices cannot be migrated; remove them first"))


def qemu_of(xml):
    """(emulator, architecture, machine type, domain type) of a VM's definition: what its host runs it with."""
    tree = etree.fromstring(xml)
    kind = tree.find("os/type")
    return (tree.findtext("devices/emulator"), kind.get("arch") if kind is not None else None,
            kind.get("machine") if kind is not None else None, tree.get("type"))


def destination_cpu(dest, tree, qemu):
    """Compare the active guest CPU. Host-dependent modes without a resolved model need manual review."""
    cpu = tree.find("cpu")
    compare = getattr(dest.wvm, "compareHypervisorCPU", None)
    if cpu is None or not cpu.findtext("model") or cpu.get("mode", "custom") != "custom" or not compare:
        return None
    try:
        result = compare(*qemu, etree.tostring(cpu, encoding="unicode"), 0)
    except libvirtError:
        return None
    if result == VIR_CPU_COMPARE_INCOMPATIBLE:
        raise util.OperationError(gettext_noop("The destination cannot provide the VM's CPU model and features (%(model)s)."),
                                  model=cpu.findtext("model"))
    return True if result in (VIR_CPU_COMPARE_IDENTICAL, VIR_CPU_COMPARE_SUPERSET) else None


class MigrationMixin:
    def check_emulator(self, emulator, arch, machine, domain_type):
        """Refuses a VM (qemu_of) this host's QEMU cannot run: no emulator at that path, which the VM's
        definition names, or one without the VM's machine type, as an older QEMU has not a newer one's."""
        if not emulator:
            return
        try:
            self.wvm.getDomainCapabilities(emulator, arch, machine, domain_type)
            return True
        except libvirtError as err:
            code = err.get_error_code()
            if code == VIR_ERR_NO_SUPPORT:
                if emulator == self.get_emulator(arch):
                    return
            elif code not in (VIR_ERR_INVALID_ARG, VIR_ERR_OPERATION_FAILED, VIR_ERR_OPERATION_UNSUPPORTED,
                              VIR_ERR_INTERNAL_ERROR, VIR_ERR_SYSTEM_ERROR, VIR_ERR_CONFIG_UNSUPPORTED):
                raise
            raise util.OperationError(
                gettext_noop("The destination host's QEMU cannot run this VM (emulator %(emulator)s, machine type %(machine)s): %(error)s"),
                emulator=emulator, machine=machine or "-", error=err) from err

    def nwfilters_unlike(self, source, names):
        """Of the network filters named and those they reference: the ones
        this host does not have, and the ones it has with other rules than
        source (another connection), each sorted. A VM runs with its host's
        filters of those names, whatever their rules."""
        def rules(wvm, name):
            return filter_rules(wvm.nwfilterLookupByName(name))

        if not names:  # the hosts are asked only about what the cards name
            return [], []
        here = set(self.get_nwfilters())
        missing, unlike, seen, todo = [], [], set(), list(names)
        while todo:
            name = todo.pop()
            if name in seen:
                continue
            seen.add(name)
            text, refs = rules(source.wvm, name)
            todo += refs
            if name not in here:
                missing.append(name)
            elif rules(self.wvm, name)[0] != text:
                unlike.append(name)
        return sorted(missing), sorted(unlike)

    def check_migration_networks(self, conn, trees):
        """Check both current and next-boot NICs before copying any disks."""
        names, filter_names = migration_requirements(trees)
        networks = sorted(names.difference(self.get_networks())) if names else []
        if networks:
            raise util.OperationError(gettext_noop("The destination host does not have these networks of the VM: %(names)s"),
                                      names=", ".join(networks))
        filters, unlike = self.nwfilters_unlike(conn, filter_names)
        if filters:
            raise util.OperationError(gettext_noop("The destination host does not have these network filters of the VM: %(names)s"),
                                      names=", ".join(filters))
        if unlike:
            raise util.OperationError(gettext_noop("These network filters of the VM have other rules on the destination host: %(names)s"),
                                      names=", ".join(unlike))
        warnings = []
        for name in sorted(names):
            target = self.get_network(name)
            if not target.isActive():
                raise util.OperationError(gettext_noop("Destination network %(name)s is inactive"), name=name)
            source = conn.wvm.networkLookupByName(name)
            profiles = [network_profile(etree.fromstring(net.XMLDesc(0))) for net in (source, target)]
            changes = network_differences(profiles)
            if "device" in changes:
                changes.remove("device")
                warnings.append((name, profiles[0]["device"], profiles[1]["device"]))
            if changes:
                raise util.OperationError(gettext_noop("Destination network %(name)s differs in %(fields)s"),
                                          name=name, fields=", ".join(changes))
        return warnings

    def moveto(self, conn, name, live, unsafe, offline, autoconverge=False, compress=False, uri=None,
               pools=None, on_copy=None, running_only=False, tls=False, bandwidth=0):
        """Migrates the VM of conn (a wvmInstance on the source) here.

        The mode follows the VM's state, read once: a running VM migrates
        live or, without live, paused for the transfer (non-live); a paused
        VM stays paused; a shut-off VM moves offline, also when the request
        was made while it ran (live). An offline request for a running or
        paused VM is refused, and with running_only a VM not running.
        unsafe, autoconverge (live only) and compress apply to a running VM. uri: the native migration URI
        (tcp://address) on the destination; None lets libvirt use the
        destination's own hostname. pools: {target: pool here} of the disks
        libvirt copies into those pools during the migration (disk_copies);
        the other disks must be on storage both hosts share. on_copy is
        called with the copies ({pool, dest}: a pool here and its path) before
        libvirt makes them. tls: QEMU sends the memory and disks over TLS (the
        hosts' certificates in /etc/pki/qemu); a shut-off VM's definition alone
        sends none. bandwidth: MiB/s of libvirt's limit, for the memory before the final switchover and for each
        copied disk; 0 leaves libvirt's own (none unless set on the host). Returns the mode and options used, for the log,
        and each copied disk's path and the path of its copy here."""
        state = conn.get_status()
        if running_only and state != 1:
            raise util.OperationError(gettext_noop("The VM is not running"))
        if state == 5:
            mode = ["offline"]
        elif state in (1, 3):
            if offline:
                raise util.OperationError(gettext_noop("A running or paused VM cannot be migrated offline"))
            mode = ["live" if live else "non-live"]
        else:
            raise util.OperationError(gettext_noop("The VM can be migrated when it is running, paused or shut off"))

        # The source definition always goes: one left behind points at the
        # same (shared) disks as the migrated VM and could be started again.
        flags = VIR_MIGRATE_PERSIST_DEST | VIR_MIGRATE_UNDEFINE_SOURCE
        if state == 5:
            flags |= VIR_MIGRATE_OFFLINE
        elif live:
            flags |= VIR_MIGRATE_LIVE
        if state == 1:
            for wanted, flag, label in (
                (unsafe, VIR_MIGRATE_UNSAFE, "unsafe"),
                (autoconverge and live, VIR_MIGRATE_AUTO_CONVERGE, "auto converge"),
                (compress, VIR_MIGRATE_COMPRESSED, "compressed"),
            ):
                if wanted:
                    flags |= flag
                    mode.append(label)

        dom = conn.instance
        # the definition the migration carries first: it has the disks a migration copies
        definitions = [dom.XMLDesc(0)]
        if state != 5:
            definitions.append(dom.XMLDesc(VIR_DOMAIN_XML_INACTIVE))
        refuse_unmovable(dom, state, definitions)
        trees = [etree.fromstring(xml) for xml in definitions]
        if state != 5:
            destination_cpu(self, trees[0], qemu_of(definitions[0]))
        self.check_migration_networks(conn, trees)
        if secrets := self.unknown_secrets([etree.fromstring(xml) for xml in definitions]):
            raise util.OperationError(gettext_noop("The destination host does not have these secrets of the VM: %(names)s"),
                                      names=", ".join(secrets))
        copies = self.disk_copies(conn, definitions, pools or {})
        if copies:
            mode.append("disks copied: " + ", ".join(f"{copy['target']} to {copy['pool'].name()}" for copy in copies))
        missing = self.missing_disks(definitions, copied={copy["path"] for copy in copies})
        if missing:
            raise util.OperationError(gettext_noop("The destination host does not have these disks of the VM: %(disks)s"),
                                      disks=[util.message(gettext_noop("%(target)s (%(source)s)"), target=target,
                                                          source=source) for target, source in missing])

        for qemu in dict.fromkeys(map(qemu_of, definitions)):
            self.check_emulator(*qemu)

        # the TPM state is a file of the source host: a live migration carries it
        tpm_state = etree.fromstring(definitions[0]).xpath("devices/tpm/backend[@type='emulator']")
        if tls and (state != 5 or copies or tpm_state):
            flags |= VIR_MIGRATE_TLS
            mode.append("TLS")
        if bandwidth and (state != 5 or copies or tpm_state):  # an offline move sends only its definition (and NVRAM)
            mode.append(f"{bandwidth} MiB/s")
        if copies or (state == 5 and tpm_state):
            if copies and on_copy is not None:
                on_copy([{"pool": copy["pool"].name(), "dest": copy["dest"]} for copy in copies])
            note = self.migrate_running(conn, state, flags, uri, copies, bandwidth)
            if note:
                mode.append(note)
        elif state == 5:
            # Workaround for a libvirt bug (RHEL-156800), see move_definition.
            # Once supported hosts all run a fixed libvirt, this branch and
            # move_definition can go: the flags above are those for
            # dom.migrate.
            self.move_definition(dom, conn)
        else:
            dom.migrate(self.wvm, flags, None, uri, bandwidth)
        return ", ".join(mode), [(copy["path"], copy["dest"]) for copy in copies]

    def migrate_running(self, conn, state, flags, uri, copies, bandwidth=0):
        """Migrates the VM of conn as a running VM, which carries its TPM
        state, while libvirt copies the disks of copies into their pools here
        (NON_SHARED_DISK), the definitions naming the new paths. A shut-off
        VM is started paused for it, its CPUs never run, and is shut off here
        after it; its UEFI variables are copied first, as this host would
        start from the firmware's template. Returns a note for the log when
        the VM could not be shut off here."""
        dom = conn.instance
        nvram = None
        xml_flags = VIR_DOMAIN_XML_SECURE | VIR_DOMAIN_XML_MIGRATABLE
        params = {
            VIR_MIGRATE_PARAM_DEST_XML: self.moved_disks(dom.XMLDesc(xml_flags), copies),
            VIR_MIGRATE_PARAM_PERSIST_XML: self.moved_disks(dom.XMLDesc(xml_flags | VIR_DOMAIN_XML_INACTIVE), copies),
        }
        if copies:
            params[VIR_MIGRATE_PARAM_MIGRATE_DISKS] = [copy["target"] for copy in copies]
            flags |= VIR_MIGRATE_NON_SHARED_DISK
        if uri:
            params[VIR_MIGRATE_PARAM_URI] = uri
        if bandwidth:
            params[VIR_MIGRATE_PARAM_BANDWIDTH] = bandwidth
        try:
            if state == 5:
                flags &= ~VIR_MIGRATE_OFFLINE
                nvram = self.copy_nvram(conn)
                dom.createWithFlags(VIR_DOMAIN_START_PAUSED)
            dom.migrate3(self.wvm, params, flags)
        except libvirtError as error:
            if state == 5:
                with contextlib.suppress(libvirtError):
                    dom.destroy()  # shut off on the source again
            self.remove_partial_copies(dom.UUIDString(), copies, error, nvram)
            raise
        if state == 5:
            try:
                self.wvm.lookupByUUIDString(dom.UUIDString()).destroy()
            except libvirtError as error:
                return f"left paused here, shut it off: {error}"
        return None

    @staticmethod
    def moved_disks(xml, copies):
        """xml with each copied disk's source at its path here; a disk is
        found by its source path before the copy, as the next start's
        definition may name it with another target (a changed bus)."""
        tree = etree.fromstring(xml)
        sources = [(source, copy["dest"]) for copy in copies for source in tree.xpath(
            "devices/disk/source[@file=$path]", path=copy["path"])]
        for source, dest in sources:
            source.set("file", dest)
        return etree.tostring(tree, encoding="unicode")

    def shares(self, conn, directory):
        """Whether this host and that of conn see directory as one, as the
        storage pools both have there are one (same_directory); False when
        not, or when it cannot be told."""
        here, there = self.pool_at(directory), conn.pool_at(directory)
        try:
            return here is not None and there is not None and self.same_directory(there, here)
        except libvirtError:
            return False  # not known to be shared: copied, never assumed

    def disk_plan(self, conn, xml):
        """How the file disks of the VM of conn (on the source) in xml, the
        definition the migration carries, can reach this host: a list of
        {target, path, capacity, shared, refusal}. shared: both hosts see the
        file at its path (shares); False when not, or when it cannot be told.
        refusal: why the disk cannot be copied, or None."""
        rows, shared = [], {}
        for disk, path in file_disks(xml):
            directory = os.path.dirname(path)
            if directory not in shared:
                shared[directory] = self.shares(conn, directory)
            try:
                volume = conn.wvm.storageVolLookupByPath(path)
            except libvirtError:
                volume = None
            rows.append({"target": disk.find("target").get("dev"), "path": path, "shared": shared[directory],
                         "capacity": volume.info()[1] if volume else None,
                         "refusal": self.copy_refusal(disk, volume)})
        return rows

    def migration_plan(self, conn, live_xml, next_xml):
        """The disks of the Migrate tab for a VM coming here (disk_plan of
        live_xml), each with the pools here it can be copied into, as
        disk_copies takes them: {free_pools, default} added, and the file
        disks of next_xml (the next start's definition) that the migration
        does not carry, which must be on shared storage. Disks of one file
        name ({same_name} added) are copied into different pools by default."""
        here = self.file_pools()
        for pool, directory in here.values():
            pool.refresh(0)
        disks = self.disk_plan(conn, live_xml)
        files = [os.path.basename(disk["path"]) for disk in disks]
        taken = {}  # file name: the pools the disks before of that name are copied into by default
        for disk, file in zip(disks, files):
            # a copy never replaces a file: a pool that has one of its name cannot take it
            disk["free_pools"] = [name for name, (pool, directory) in sorted(here.items())
                                  if self._find_volume(pool, file) is None]
            # a copy goes by default to the pool on the same directory, else the first,
            # but not where another disk of its name goes
            free = [name for name in disk["free_pools"] if name not in taken.get(file, [])]
            names = [name for name in free if here[name][1] == os.path.dirname(disk["path"])] or free
            disk["default"] = names[0] if names else None
            disk["same_name"] = files.count(file) > 1
            if not disk["shared"]:
                taken.setdefault(file, []).append(disk["default"])
        carried = {disk["path"] for disk in disks}
        pending = [row for row in self.disk_plan(conn, next_xml) if row["path"] not in carried]
        return disks, pending

    @staticmethod
    def copy_refusal(disk, volume):
        """Why the disk (its volume on the source, None if no pool has it) cannot be copied, or None."""
        if disk.get("device") != "disk":
            return gettext_noop("an image is not copied; eject it first")
        if disk.find("readonly") is not None or disk.find("encryption") is not None \
                or disk.find("source/encryption") is not None:
            return gettext_noop("a read-only or encrypted disk is not copied")
        driver = disk.find("driver")
        if driver is None or driver.get("type") not in ("raw", "qcow2"):
            return gettext_noop("only raw and qcow2 disks are copied")
        if volume is None:
            return gettext_noop("no storage pool of the source host has it")
        if ElementTree.fromstring(volume.XMLDesc(0)).findtext("backingStore/path"):
            return gettext_noop("a disk with a backing file is not copied")
        return None

    def disk_copies(self, conn, definitions, pools):
        """The copies of the disks pools names a pool here for: {target, path,
        dest, pool}, from the first of definitions (XML, the one the migration
        carries). Each other file disk (see disk_plan), also of the next
        start's definition, must be on shared storage. A copy never replaces a file: one
        of the same name in the pool refuses it (libvirt would write into it).
        Every problem is named in one refusal."""
        here = self.file_pools() if pools else {}
        copies, problems, targets, carried = [], [], set(), set()
        for row in self.disk_plan(conn, definitions[0]):
            targets.add(row["target"])
            carried.add(row["path"])
            name = pools.get(row["target"])
            disk = {"target": row["target"], "path": row["path"]}
            if not name:
                if not row["shared"]:
                    problems.append(util.message(gettext_noop(
                        "%(target)s (%(path)s): the destination host does not share it; choose a pool to copy it to"),
                        **disk))
                continue
            if row["refusal"]:
                problems.append(util.message(gettext_noop("%(target)s (%(path)s): %(refusal)s"), **disk,
                                             refusal=[util.message(row["refusal"])]))
                continue
            if name not in here:
                problems.append(util.message(gettext_noop(
                    "%(target)s (%(path)s): the destination host has no pool %(pool)s for disk files"), **disk, pool=name))
                continue
            pool, directory = here[name]
            pool.refresh(0)
            file = os.path.basename(row["path"])
            if self._find_volume(pool, file) is not None:
                problems.append(util.message(gettext_noop(
                    "%(target)s (%(path)s): pool %(pool)s of the destination host already has a file %(file)s"),
                    **disk, pool=name, file=file))
                continue
            # one file, one copy: the definitions name a disk's copy by its path
            other = next((copy for copy in copies if copy["dest"] == f"{directory}/{file}"
                          or copy["path"] == row["path"]), None)
            if other is not None:
                problems.append(util.message(gettext_noop("%(target)s (%(path)s): another disk is copied to %(dest)s"),
                                             **disk, dest=other["dest"]))
                continue
            copies.append({"target": row["target"], "path": row["path"], "dest": f"{directory}/{file}",
                           "pool": pool})
        problems += [util.message(gettext_noop("%(target)s: the VM has no disk file to copy"), target=target)
                     for target in pools.keys() - targets if pools[target]]
        for xml in definitions[1:]:
            problems += [util.message(gettext_noop(
                "%(target)s (%(path)s) of the next start: the destination host does not share it"),
                target=row["target"], path=row["path"])
                for row in self.disk_plan(conn, xml) if row["path"] not in carried and not row["shared"]]
        if problems:
            raise util.OperationError(gettext_noop("The disks cannot be migrated: %(problems)s"), problems=problems)
        return copies

    def remove_partial_copies(self, uuid, copies, error, nvram=None):
        """Deletes the copies libvirt made here for a migration that failed,
        and the copy of its NVRAM file, while this host has no VM of uuid (a
        VM here has them as its disks)."""
        try:
            self.wvm.lookupByUUIDString(uuid)
            return
        except libvirtError as lookup_error:
            if lookup_error.get_error_code() != VIR_ERR_NO_DOMAIN:
                raise util.OperationError(
                    gettext_noop("%(error)s; remove the partial disk copies from the destination host: %(copies)s"),
                    error=error, copies=", ".join(copy["dest"] for copy in copies)) from error
        left = []
        for copy in copies:
            copy["pool"].refresh(0)
            volume = self._find_volume(copy["pool"], os.path.basename(copy["dest"]))
            try:
                if volume is not None:
                    volume.delete(0)
            except libvirtError:
                left.append(copy["dest"])
        try:
            self.delete_nvram(nvram)
        except libvirtError:
            left.append(f"{NVRAM_DIR}/{nvram}")
        if left:
            raise util.OperationError(
                gettext_noop("%(error)s; remove the partial disk copies from the destination host: %(left)s"), error=error, left=', '.join(left)
            ) from error

    def copy_nvram(self, conn):
        """Copies the UEFI variables file of the shut-off VM of conn (on the
        source) from libvirt's NVRAM directory there to the same path here,
        unless both hosts share that directory. Returns the copy's name. A
        file elsewhere is refused: it would stay behind, and the VM start
        here from the firmware's template."""
        path = conn.get_nvram()
        if not path:
            return None
        if os.path.dirname(path) != NVRAM_DIR:
            raise util.OperationError(gettext_noop(
                "The NVRAM file %(path)s is not in libvirt's NVRAM directory %(dir)s and cannot be copied"),
                path=path, dir=NVRAM_DIR)
        name = os.path.basename(path)
        with conn._nvram_pool() as source, self._nvram_pool() as target:
            vol = self._find_volume(source, name)
            if vol is None:
                return None  # never started: libvirt creates it at the first start
            if self.same_directory(source, target):
                if self._find_volume(target, name) is None:
                    raise util.OperationError(gettext_noop("The destination host cannot see the NVRAM file %(path)s"), path=path)
                return None
            self.upload_volume(target, name, conn.download_volume(vol))
        return name

    def delete_nvram(self, name):
        if name:
            with self._nvram_pool() as pool:
                pool.storageVolLookupByName(name).delete(0)

    def unknown_secrets(self, trees):
        """The secrets that the VM definitions in trees name (in their disks,
        host devices and vTPM) and this host does not have, by UUID or usage,
        sorted: libvirt defines such a VM, and it then does not start."""
        refs = {(ref.get("uuid"), REF_USAGE_TYPES.get(ref.get("type")), ref.get("usage"))
                for tree in trees for ref in tree.xpath("devices//secret")}
        refs |= {(uuid, None, None) for tree in trees for uuid in tree.xpath("devices/tpm/backend/encryption/@secret")}
        if not refs:  # the host is asked only when the VM names one
            return []
        have = self.get_secrets_info()
        uuids = {secret["uuid"] for secret in have}
        usages = {(secret["usage_type"], secret["usage"]) for secret in have}
        return sorted(uuid or usage for uuid, usage_type, usage in refs
                      if (uuid.lower() not in uuids if uuid else (usage_type, usage) not in usages))

    def missing_disks(self, definitions, copied=(), *, refresh=True, local=False):
        """(target, source) of the disks in the VM definitions (XML) that are
        not volumes of this host's active storage pools: the VM's own files,
        their backing files (as the definition or this host's volume lists
        them), CD-ROM images, block devices and pool volumes. Network disks
        (RBD, iSCSI, ...) are reached the same way from every host and are not
        checked; other types (dir, nvme, ...) cannot be and count as missing.
        A volume of an LVM or disk pool here counts as missing too: such
        storage is each host's own, and one of the same name is other data.
        Pools are refreshed before a disk counts as missing, as a file another
        host made on shared storage is listed after that."""
        disks = {}
        for xml in definitions:
            for disk in ElementTree.fromstring(xml).iter("disk"):
                target = disk.find("target")
                target = target.get("dev") if target is not None else "?"
                for element in (disk, *disk.iter("backingStore")):
                    source = element.find("source")
                    kind = element.get("type")
                    if source is None or kind == "network":
                        continue
                    if kind == "volume":
                        disks[(source.get("pool"), source.get("volume"))] = target
                    elif kind in ("file", "block") and (source.get("file") or source.get("dev")):
                        if element is disk and source.get("file") in copied:
                            continue
                        disks[(None, source.get("file") or source.get("dev"))] = target
                    elif kind not in ("file", "block"):
                        disks[(kind, None)] = target

        def missing():
            checked, unseen, queue = set(), [], list(disks.items())
            while queue:
                key, target = queue.pop()
                if key in checked:
                    continue
                checked.add(key)
                volume = self.find_volume(*key)
                if volume is None or (not local and ElementTree.fromstring(
                        volume.storagePoolLookupByVolume().XMLDesc(0)).get("type") in ("logical", "disk")):
                    unseen.append((target, key))
                    continue
                backing = ElementTree.fromstring(volume.XMLDesc(0)).findtext("backingStore/path")
                if backing and "://" not in backing:  # a URI is a network backing image
                    queue.append(((None, backing), target))
            return unseen

        if refresh and missing():
            for pool in self.wvm.listAllStoragePools(VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE):
                with contextlib.suppress(libvirtError):
                    pool.refresh(0)
        return [(target, self.disk_label(*key)) for target, key in missing()]

    @staticmethod
    def disk_label(pool, name):
        if name is None:
            return [util.message(gettext_noop("%(type)s disk, cannot be checked"), type=pool)]
        return name if pool is None else f"{pool}/{name}"

    def find_volume(self, pool, name):
        """The volume name of pool, or with pool None the volume at path name;
        None when this host has none (or name is None: a disk type that
        cannot be checked)."""
        if name is None:
            return None
        try:
            if pool is None:
                return self.wvm.storageVolLookupByPath(name)
            pool = self.wvm.storagePoolLookupByName(pool)
            return pool.storageVolLookupByName(name) if pool.isActive() else None
        except libvirtError as error:
            if error.get_error_code() in (VIR_ERR_NO_STORAGE_VOL, VIR_ERR_NO_STORAGE_POOL):
                return None
            raise

    def move_definition(self, dom, conn):
        """Migrates a shut-off VM: that is only its definition, as the disks
        are on storage both hosts share, and its UEFI variables file
        (copy_nvram; a VM with TPM state migrates paused: migrate_running). The destination's
        qemu migration hook does not run for it.

        Workaround, to be removed in a later version: libvirt's own offline
        migration (VIR_MIGRATE_OFFLINE) fails with "operation failed: domain
        is no longer running" on libvirt builds that have upstream commit
        a4f610ff ("Always offer block dirty bitmaps during migration") but not
        its fix 59fde80f, which is in libvirt 12.2.0. RHEL backported the
        first (RHEL-145770) and tracks the fix as RHEL-156800; RHEL/Rocky 9.8
        with libvirt 11.10.0-12.el9_8 is affected. When supported hosts all
        have the fix, offline migration can go back to dom.migrate."""
        for lookup, key in ((self.wvm.lookupByUUIDString, dom.UUIDString()), (self.wvm.lookupByName, dom.name())):
            try:
                lookup(key)
            except libvirtError as error:
                if error.get_error_code() != VIR_ERR_NO_DOMAIN:
                    raise
            else:
                raise util.OperationError(gettext_noop("The destination host already has a VM %(key)s"), key=key)

        xml = dom.XMLDesc(VIR_DOMAIN_XML_SECURE | VIR_DOMAIN_XML_MIGRATABLE)
        autostart = dom.autostart()
        nvram = self.copy_nvram(conn)
        try:
            new = self.wvm.defineXML(xml)
        except Exception:
            self.delete_nvram(nvram)
            raise
        try:
            # libvirt refuses to undefine a VM with NVRAM or backup checkpoints without these; the file stays for
            # the cleanup, the checkpoints are this host's (the next backup is full)
            dom.undefineFlags(VIR_DOMAIN_UNDEFINE_KEEP_NVRAM | VIR_DOMAIN_UNDEFINE_CHECKPOINTS_METADATA)
            try:
                started = dom.isActive()
            except libvirtError as error:
                if error.get_error_code() != VIR_ERR_NO_DOMAIN:
                    raise
                started = False  # gone from the source: the move is done
            if started:
                # started meanwhile by another client: it stays on the source
                dom.connect().defineXML(xml).setAutostart(autostart)
                raise util.OperationError(gettext_noop("The VM was started on the source host during the migration"))
        except Exception as error:
            self.undo_definition(dom, new, error)  # raises when the destination keeps the VM
            self.delete_nvram(nvram)
            raise

    @staticmethod
    def undo_definition(dom, new, error):
        """After a failed move, the VM is defined on one host only: the
        destination definition goes only while the source still has its own."""
        try:
            on_source = dom.isPersistent()
        except libvirtError:
            on_source = False
        if not on_source:
            raise util.OperationError(
                gettext_noop("%(error)s; the VM may now be defined only on the destination host: check both hosts"), error=error
            ) from error
        try:
            new.undefineFlags(VIR_DOMAIN_UNDEFINE_KEEP_NVRAM)
        except libvirtError as undo_error:
            raise util.OperationError(
                gettext_noop("%(error)s; the VM is now defined on both hosts, remove it from the destination: %(undo_error)s"), error=error, undo_error=undo_error
            ) from error
