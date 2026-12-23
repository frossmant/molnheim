# Modified for Molnheim.
from django.utils.translation import gettext_noop
import os.path
import time
from libvirt import (
    VIR_DOMAIN_XML_SECURE,
    VIR_ERR_NO_STORAGE_VOL,
    VIR_DOMAIN_SNAPSHOT_CREATE_ATOMIC,
    VIR_DOMAIN_SNAPSHOT_CREATE_DISK_ONLY,
    VIR_DOMAIN_SNAPSHOT_CREATE_QUIESCE,
    VIR_DOMAIN_SNAPSHOT_REVERT_PAUSED,
    VIR_DOMAIN_SNAPSHOT_REVERT_RUNNING,
    VIR_ERR_CONFIG_UNSUPPORTED,
    VIR_ERR_OPERATION_INVALID,
    VIR_DOMAIN_SNAPSHOT_LIST_INTERNAL,
    VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL,
    libvirtError,
)
from datetime import datetime, timezone
from lxml import etree
from vrtManager import util
from . import PERSISTENT_XML, check_snapshot_name, logger


def check_snapshot_disks(tree):
    """The live disk topology needed by external snapshots."""
    for disk in tree.xpath("devices/disk"):
        dev = disk.xpath("string(target/@dev)")
        if disk.get("device") in ("cdrom", "floppy"):
            if disk.xpath("source/@file|source/@dev|source/@name"):
                raise util.OperationError(gettext_noop("Eject the media from %(dev)s first"), dev=dev)
        elif disk.get("type") != "file":
            raise util.OperationError(gettext_noop("Disk %(dev)s is not a file; external snapshots need file disks"), dev=dev)


def snapshot_warning(xml):
    try:
        check_snapshot_disks(etree.fromstring(xml))
    except util.OperationError as error:
        return str(error)
    return ""


class SnapshotsMixin:
    def _snapshot_chain_files(self, tops):
        """The files of this VM's external snapshots that these disk images
        grow from or that grow from them: the backing files snapshots were
        taken on, down the chain, the overlays of snapshots off the chain
        (newer ones kept after a revert), and the snapshots' memory files. A
        backing file the VM started from (a template) is no snapshot point
        and ends the chain; an overlay that does not grow from the chain (a
        disk detached since) stays."""
        points, overlays, memory = set(), set(), []
        for snap in self.instance.listAllSnapshots(VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL):
            tree = etree.fromstring(snap.getXMLDesc(0))
            memory += tree.xpath("memory/@file")
            overlays.update(tree.xpath("disks/disk/source/@file"))
            saved = self._saved_definition(tree)
            if saved is not None:
                points.update(self._disk_sources(saved).values())
        files = list(tops)
        for path in tops:
            while (path := self.backing_path(path)) in points and path not in files:
                files.append(path)
        grew = True
        while grew:
            grew = False
            for top in overlays.difference(files):
                if top in files:  # reached by a branch in this pass
                    continue
                branch, path = [top], top
                while (path := self.backing_path(path)) in points | overlays and path not in files:
                    branch.append(path)
                if path in files:
                    files += branch
                    grew = True
        return files[len(tops):] + memory

    def create_snapshot(self, name, desc=None):
        self._check_snapshot_state()
        if self.instance.snapshotListNames(VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL):
            raise util.OperationError(gettext_noop("The VM has external snapshots; internal snapshots cannot be mixed with them"))
        state = "shutoff" if self.get_status() == 5 else "running"
        name_esc = util.xml_escape(name)
        desc_esc = util.xml_escape(desc) if desc else ""
        xml = """<domainsnapshot>
                     <name>%s</name>
                     <description>%s</description>
                     <state>%s</state>
                     <creationTime>%d</creationTime>""" % (
            name_esc,
            desc_esc,
            state,
            time.time(),
        )
        # libvirt decides whether this firmware/NVRAM supports internal
        # snapshots; the domain definition is never rewritten for it.
        xml += self._XMLDesc(VIR_DOMAIN_XML_SECURE)
        xml += """<active>0</active>
                  </domainsnapshot>"""
        self.instance.snapshotCreateXML(xml, 0)

    def check_external_snapshot(self, name):
        """Refuses (OperationError) an external snapshot of name the VM cannot take, reading only:
        its state, internal snapshots, the name taken, snapshots newer than the current one, a disk
        that is no file or media still inserted. The VM's live definition, parsed."""
        check_snapshot_name(name)
        self._check_snapshot_state()
        if self.instance.snapshotListNames(VIR_DOMAIN_SNAPSHOT_LIST_INTERNAL):
            raise util.OperationError(gettext_noop("The VM has internal snapshots; external snapshots cannot be mixed with them"))
        if name in self.instance.snapshotListNames(0):
            raise util.OperationError(gettext_noop("A snapshot named %(name)s already exists"), name=name)
        if self.instance.hasCurrentSnapshot(0):
            if self.instance.snapshotCurrent(0).numChildren(0):
                raise util.OperationError(gettext_noop("Newer snapshots exist after the last revert; delete them first"))
        elif self.instance.snapshotListNames(0):
            # only after changes outside Molnheim; a create would start a second root
            raise util.OperationError(gettext_noop("No snapshot is current; revert to a snapshot first"))
        tree = etree.fromstring(self._XMLDesc(0))
        check_snapshot_disks(tree)
        return tree

    def create_external_snapshot(self, name, desc="", memory=False, quiesce=False, free_percent=10, free_min_gib=1):
        """A disk-only snapshot, or with memory too (running VMs only). Every
        disk gets a libvirt-named overlay next to it; the memory file goes
        next to the first disk. quiesce: the guest agent freezes the guest's
        file systems for a disk-only snapshot of a running VM (libvirt
        accepts it only without memory, which keeps the whole state anyway).
        free_percent, free_min_gib: the free space each pool keeps (see
        _check_snapshot_space)."""
        if quiesce:
            if memory:
                raise util.OperationError(gettext_noop("A snapshot with memory is not quiesced; it keeps the whole guest state"))
            if self.get_status() != 1:
                raise util.OperationError(gettext_noop("Only a running VM's file systems can be frozen"))
            if not self.is_agent_ready():
                raise util.OperationError(gettext_noop("The QEMU guest agent is not connected; it freezes the file systems"))
        tree = self.check_external_snapshot(name)
        disks = list(self._disk_sources(tree).values())
        # free space, and the top overlays, are known to the pools only after
        # a refresh; nothing has changed yet when it fails
        try:
            self.refresh_instance_pools()
        except libvirtError as err:
            raise util.OperationError(
                gettext_noop("The storage pools could not be refreshed, so their free space is unknown: %(err)s"), err=err
            ) from None
        memory_xml, memory_pool = self._snapshot_memory(name, disks) if memory else ("", None)
        self._check_snapshot_space(disks, memory_pool, free_percent, free_min_gib)
        xml = (
            f"<domainsnapshot><name>{name}</name>"
            f"<description>{util.xml_escape(desc)}</description>{memory_xml}</domainsnapshot>"
        )
        flags = VIR_DOMAIN_SNAPSHOT_CREATE_ATOMIC
        if not memory:
            flags |= VIR_DOMAIN_SNAPSHOT_CREATE_DISK_ONLY
        if quiesce:
            self.ping_agent()
            flags |= VIR_DOMAIN_SNAPSHOT_CREATE_QUIESCE
        if not self.instance.isActive():  # libvirt 11.10 makes no offline external snapshot while a checkpoint exists
            self.drop_checkpoint_metadata()
        self.instance.snapshotCreateXML(xml, flags)
        self._refresh_pools_after_snapshot()

    def _snapshot_memory(self, name, disks):
        """The <memory> element of a snapshot that saves memory, and the
        storage pool its file goes into: the pool of the first disk."""
        if self.get_status() != 1:
            raise util.OperationError(gettext_noop("Memory is saved only from a running VM"))
        if not disks:
            raise util.OperationError(gettext_noop("The VM has no disk to keep its memory next to"))
        try:
            pool = self.get_volume_by_path(disks[0]).storagePoolLookupByVolume()
        except libvirtError:
            raise util.OperationError(gettext_noop("%(disk)s is not in a storage pool; memory is saved only into one"),
                                      disk=disks[0]) from None
        path = os.path.join(os.path.dirname(disks[0]), f"{self.get_uuid()}.{name}.mem")
        return f"<memory snapshot='external' file='{util.xml_escape(path)}'/>", pool.name()

    def _check_snapshot_space(self, disks, memory_pool, free_percent, free_min_gib):
        """Each storage pool with a disk of the VM keeps free_percent of the
        virtual size of those disks free, at least free_min_gib GiB, and the
        pool of the memory file the VM's memory on top. The
        overlays grow as the guest writes, and a delete merges them down.
        This is checked before the snapshot only; nothing is reserved. A
        disk in no pool is not checked."""
        needed, pools = {}, {}
        for path in disks:
            try:
                vol = self.get_volume_by_path(path)
            except libvirtError as err:
                if err.get_error_code() != VIR_ERR_NO_STORAGE_VOL:
                    raise
                continue
            pool = vol.storagePoolLookupByVolume()
            pools[pool.name()] = pool
            needed[pool.name()] = needed.get(pool.name(), 0) + vol.info()[1] * free_percent / 100
        for name in needed:
            needed[name] = max(needed[name], free_min_gib * 1024**3)
        if memory_pool:
            needed[memory_pool] += self.get_cur_memory() * 1024 * 1024
        for name, size in needed.items():
            free = pools[name].info()[3]
            if free < size:
                raise util.OperationError(gettext_noop(
                    "Storage pool %(pool)s has %(free).1f GiB free; the snapshot needs %(size).1f GiB (%(percent)g%% "
                    "of the VM's disks in it, at least %(minimum)g GiB, and the memory if it is saved)"),
                    pool=name, free=free / 1024**3, size=size / 1024**3, percent=free_percent, minimum=free_min_gib)

    def check_external_revert(self, name):
        """Refuses a revert that cannot work, before anything changes; returns
        the snapshot."""
        snap = self._snapshot(name, external=True)
        self._check_snapshot_state()
        tree = etree.fromstring(snap.getXMLDesc(0))
        # Snapshots of UEFI VMs taken before Molnheim used libvirt's
        # snapshot API saved the loader switched to rom; a revert would
        # restore that.
        saved = self._saved_definition(tree)
        saved_loader = saved.xpath("string(os/loader/@type)") if saved is not None else ""
        current_loader = util.get_xml_path(self._XMLDesc(PERSISTENT_XML), "/domain/os/loader/@type")
        if saved_loader == "rom" and current_loader == "pflash":
            raise util.OperationError(
                gettext_noop("This snapshot was taken by an older version on a UEFI VM and cannot be reverted; delete it instead")
            )
        return snap

    def revert_external_snapshot(self, name):
        """libvirt returns the disks and the definition to the snapshot's. A
        disk-only snapshot keeps the VM running, paused or shut off as it is;
        a snapshot with memory resumes the VM as it was saved. Returns the
        files libvirt left behind (see _left_behind)."""
        snap = self.check_external_revert(name)
        tree = etree.fromstring(snap.getXMLDesc(0))
        if tree.find("memory[@snapshot='external']") is not None:
            flags = 0
        else:
            flags = {1: VIR_DOMAIN_SNAPSHOT_REVERT_RUNNING, 3: VIR_DOMAIN_SNAPSHOT_REVERT_PAUSED}.get(
                self.get_status(), 0
            )
        before = self._snapshot_files()
        # libvirt names the new overlays after the second, so a revert within
        # the second of the previous one finds them taken, after it has
        # already stopped a running VM; one retry a second later finishes it.
        try:
            self.instance.revertToSnapshot(snap, flags)
        except libvirtError as err:
            if err.get_error_code() != VIR_ERR_CONFIG_UNSUPPORTED or "already exists" not in str(err):
                raise
            time.sleep(1)
            try:
                self.instance.revertToSnapshot(snap, flags)
            except libvirtError as retry_err:
                failed = (gettext_noop("The revert failed twice; try again in a moment (%(error)s). The VM is running.")
                          if self.instance.isActive() else
                          gettext_noop("The revert failed twice; try again in a moment (%(error)s). The VM is shut off."))
                raise util.OperationError(failed, error=retry_err) from None
        return self._left_behind(before)

    def delete_external_snapshot(self, name):
        """libvirt merges the snapshot's overlays and removes its files.
        Returns the files it left behind (see _left_behind)."""
        snap = self._snapshot(name, external=True)
        self._check_snapshot_state()
        before = self._snapshot_files()
        snap.delete(0)
        return self._left_behind(before)

    def _snapshot_files(self):
        """(disks, snapshot files, snapshot points): the files each disk uses
        by target, the external snapshots' own files (overlays, memory), and
        the files snapshots were taken on, which libvirt's overlays sit on."""
        disks = {
            disk.xpath("string(target/@dev)"): set(disk.xpath(".//source/@file"))
            for disk in etree.fromstring(self.instance.XMLDesc(0)).xpath("devices/disk[@device='disk']")
        }
        own, points = set(), set()
        for snap in self.instance.listAllSnapshots(VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL):
            tree = etree.fromstring(snap.getXMLDesc(0))
            own.update(tree.xpath("disks/disk/source/@file|memory/@file"))
            saved = self._saved_definition(tree)
            if saved is not None:
                points.update(self._disk_sources(saved).values())
        return disks, own, points | own

    def snapshot_files_state(self):
        """_snapshot_files as plain lists, recorded before a snapshot change."""
        disks, own, points = self._snapshot_files()
        return {"disks": {dev: sorted(files) for dev, files in disks.items()},
                "own": sorted(own), "points": sorted(points)}

    def left_behind_since(self, state):
        """_left_behind from a state recorded by snapshot_files_state."""
        before = ({dev: set(files) for dev, files in state["disks"].items()}, set(state["own"]), set(state["points"]))
        return self._left_behind(before)

    def _refresh_pools_after_snapshot(self):
        """Refresh the pools once libvirt has changed the snapshot files. The
        snapshot operation is done by then, so an error is only logged;
        returns whether the pools are current."""
        try:
            self.refresh_instance_pools()
        except libvirtError as err:
            logger.warning("Storage pools of %s were not refreshed after a snapshot change: %s", self.instance.name(), err)
            return False
        return True

    def _left_behind(self, before):
        """Files libvirt merged or discarded but could not remove: it only
        logs a warning then (on NFS it removes them as the qemu user, who
        needs write access to their directory). Only a snapshot's own file or
        an overlay on a snapshot point counts; a disk a revert detached is
        kept on purpose, and a file another VM on this host uses (or one
        below it) is not reported. A file outside every storage pool is not
        checked, nor is anything when the pools could not be refreshed (a
        stale pool still lists the removed files) or another VM's files cannot
        be read (paths_in_use)."""
        disks, own, points = before
        if not self._refresh_pools_after_snapshot():
            return []
        now_disks, now_own, _ = self._snapshot_files()
        # only disks still attached: one a revert detached keeps its files,
        # whatever they sit on
        attached = set().union(*(files for dev, files in disks.items() if dev in now_disks))
        left = []
        for path in sorted((attached | own) - set().union(now_own, *now_disks.values())):
            try:
                vol = self.get_volume_by_path(path)
                if path not in own and util.get_xml_path(vol.XMLDesc(0), "/volume/backingStore/path") not in points:
                    continue
            except libvirtError:  # not in a pool, or removed meanwhile
                continue
            left.append(path)
        if left:
            # another VM on this host may use one; their own backing files
            # do not keep each other, but a file in use keeps the files below it
            try:
                in_use = self.paths_in_use(own=left)
            except util.InUse:
                return []
            for path in [path for path in left if path in in_use]:
                while (path := self.backing_path(path)) and path not in in_use:
                    in_use.add(path)
            left = [path for path in left if path not in in_use]
        return left

    @staticmethod
    def _disk_sources(xml):
        """Target dev -> source file of the disks (not CD-ROMs) in a domain definition."""
        tree = etree.fromstring(xml) if isinstance(xml, str) else xml
        return {
            disk.xpath("string(target/@dev)"): disk.xpath("string(source/@file|source/@dev|source/@name)")
            for disk in tree.xpath("devices/disk[@device='disk']")
        }

    @staticmethod
    def _saved_definition(tree):
        """The definition a revert to this snapshot restores as the persistent one."""
        definition = tree.find("inactiveDomain")
        return tree.find("domain") if definition is None else definition

    def get_snapshot(self, flag):
        """Snapshots of one kind (VIR_DOMAIN_SNAPSHOT_LIST_INTERNAL or
        _EXTERNAL), with whether each saved memory, is the current one, and
        which disks a revert to it detaches: from the persistent definition,
        and on a running VM from the live one too (a disk hot-plugged only)."""
        persistent_disks = self._disk_sources(self._XMLDesc(PERSISTENT_XML))
        live_disks = self._disk_sources(self._XMLDesc(0)) if self.instance.isActive() else {}
        snapshots = []
        for snap in self.instance.listAllSnapshots(flag):
            tree = etree.fromstring(snap.getXMLDesc(0))
            definition = self._saved_definition(tree)
            saved_disks = self._disk_sources(definition) if definition is not None else {}
            # a revert of a running VM restores what ran when the snapshot was taken
            ran = tree.find("domain")
            saved_live_disks = self._disk_sources(ran) if ran is not None else saved_disks
            detaches = {dev: path for dev, path in persistent_disks.items() if dev not in saved_disks}
            for dev, path in live_disks.items():
                if dev not in saved_live_disks:
                    detaches.setdefault(dev, path)
            snapshots.append(
                {
                    # aware: sorted in UTC, shown in the panel's time zone
                    "date": datetime.fromtimestamp(int(tree.findtext("creationTime")), timezone.utc),
                    "name": snap.getName(),
                    "parent": tree.findtext("parent/name") or "",
                    "description": tree.findtext("description") or "",
                    "memory": tree.find("memory[@snapshot='external']") is not None,
                    "current": bool(snap.isCurrent(0)),
                    "children": snap.numChildren(0),
                    "detaches": [{"dev": dev, "path": path} for dev, path in detaches.items()],
                }
            )
        return snapshots

    def get_snapshot_jobs(self):
        """Block jobs (snapshot merges) running on the VM's disks. libvirt
        merges a shut-off VM's snapshot as an offline block job; a libvirt
        without offline jobs refuses the query for an inactive VM, which
        means no job."""
        active = self.instance.isActive()
        jobs = []
        for dev in self._disk_sources(self._XMLDesc(0 if active else PERSISTENT_XML)):
            try:
                info = self.instance.blockJobInfo(dev, 0)
            except libvirtError as err:
                if active or err.get_error_code() != VIR_ERR_OPERATION_INVALID:
                    raise
                info = None
            if info:
                jobs.append({"dev": dev, "cur": info["cur"], "end": info["end"]})
        return jobs

    def _snapshot(self, name, external):
        """The named snapshot; a snapshot of the other kind is refused."""
        flag = VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL if external else VIR_DOMAIN_SNAPSHOT_LIST_INTERNAL
        if name not in self.instance.snapshotListNames(flag):
            missing = (gettext_noop("The VM has no external snapshot named %(name)s") if external
                       else gettext_noop("The VM has no internal snapshot named %(name)s"))
            raise util.OperationError(missing, name=name)
        return self.instance.snapshotLookupByName(name, 0)

    def _check_snapshot_state(self):
        """Refusals shared by snapshot create, revert and delete, internal and
        external. The internal/external mix is checked only on create, so a
        VM that is already mixed can still be cleaned up."""
        if self.instance.hasManagedSaveImage(0):
            raise util.OperationError(gettext_noop("The VM has a saved state; start it or remove the saved state first"))
        if self.get_snapshot_jobs():
            raise util.OperationError(gettext_noop("A snapshot job is still running on this VM; try again when it ends"))

    def snapshot_delete(self, snapshot):
        self._check_snapshot_state()
        self._snapshot(snapshot, external=False).delete(0)

    def check_internal_revert(self):
        """Refuses a revert to an internal snapshot, before anything changes,
        unless the VM is shut off."""
        if self.get_status() != 5:
            raise util.OperationError(gettext_noop("Shut the VM down to revert to an internal snapshot"))
        self._check_snapshot_state()

    def snapshot_revert(self, snapshot):
        """An internal snapshot is reverted to on a shut-off VM; one of a
        running VM starts it again as it was then."""
        self.check_internal_revert()
        self.instance.revertToSnapshot(self._snapshot(snapshot, external=False), 0)
