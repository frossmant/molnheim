"""Single files out of a backup. guestfish, of the package guestfs-tools, runs on a host that has the target's pool and opens
the backup's disks there, read-only, in a small VM of its own: nothing of the guest's is mounted on the host. The panel reaches
the host over SSH."""
import re
import subprocess
import tempfile
from dataclasses import dataclass

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_noop as _
from libvirt import libvirtError

from computes.models import Compute
from computes.remote import ssh, words
from vrtManager.backup import target_pool
from vrtManager.connection import CONN_SSH, wvmConnect
from vrtManager.util import OperationError

from .models import BackupFile

TIMEOUT = 180  # seconds until a listing is given up; its VM starts in a few, or in many without KVM
DOWNLOAD = 6 * 3600
MISSING, NO_SSH, LATE = 97, 255, 124  # exit codes: the host has no guestfish, ssh's own, timeout's
CHUNK = 256 * 1024
MOST = 5000  # entries of a folder that are listed
OWN = ""  # the guest's own layout, in the place of one file system
ENTRY = re.compile(r"^([-dlbcps])[-rwxsStT]{9}\S*\s+\d+\s+\S+\s+\S+\s+(\d+)\s+(\S+\s+\S+\s+\S+)\s(.+)$")
SYSTEM = re.compile(r"^(\S+): (\S+)$")


@dataclass(frozen=True)
class Entry:
    name: str
    kind: str  # "d", "-" or "l": others are left out
    size: int
    changed: str
    target: str = ""


def clean(path):
    """An absolute path without "." and ".."; raises OperationError."""
    if "\0" in path or len(path) > 4096:
        raise OperationError(_("This is not a path"))
    parts = []
    for part in path.split("/"):
        if part == "..":
            parts = parts[:-1]
        elif part not in ("", "."):
            parts.append(part)
    return "/" + "/".join(parts)


def _script(disks, system, *command, limit=TIMEOUT):
    """guestfish with the disks, the file system mounted (the guest's own layout: as its fstab says) and the command."""
    drives = [word for path, kind in disks for word in (f"--format={kind}", "-a", path)]
    if system is None:
        mount = ["run", ":"]
    elif system == OWN:
        mount, drives = [], ["-i", *drives]
    else:
        mount = ["run", ":", "mount-ro", system, "/", ":"]
    return (f"export LC_ALL=C LIBGUESTFS_BACKEND=direct PATH=/usr/sbin:/usr/bin:/sbin:/bin\n"
            f"command -v guestfish >/dev/null || exit {MISSING}\n"
            f"exec timeout {limit} guestfish --ro {words(*drives, *mount, *command)}\n").encode()


class Reader:
    """Reads a backup by the first host that can."""

    def __init__(self, backup):
        self.backup = backup
        self.files = list(backup.files.filter(role=BackupFile.DISK).order_by("dev"))

    def _hosts(self):
        """(host, [(the disk's path there, its format)]) of each that has the pool and is reached over SSH."""
        found = False
        for host in Compute.objects.filter(type=CONN_SSH, backuptargetpool__target=self.backup.target).order_by("name"):
            found = True
            row = self.backup.target.pool_on(host)
            try:
                pool = target_pool(wvmConnect(host.hostname, host.login, host.password, host.type), row.pool, row.pool_uuid)
                yield host, [(pool.storageVolLookupByName(disk.volume).path(), disk.format or "raw") for disk in self.files]
            except (libvirtError, OperationError):
                continue
        if not found:
            raise OperationError(_("No host that the panel reaches over SSH has a pool of this backup target"))

    def _start(self, system, *command, **options):
        """(process, its first output, the file of its errors) on the first host with guestfish."""
        missing = []
        for host, disks in self._hosts():
            errors = tempfile.TemporaryFile()
            try:
                process = subprocess.Popen(ssh(host), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors)
                process.stdin.write(_script(disks, system, *command, **options))
                process.stdin.close()
            except (OSError, ValidationError):
                continue
            first = process.stdout.read1(CHUNK)
            if not first and process.wait() == MISSING:
                missing.append(host.name)
                continue
            if not first and process.returncode == NO_SSH:
                continue
            return process, first, errors
        if missing:
            raise OperationError(_("guestfish is not installed on %(hosts)s. Install the package guestfs-tools there (libguestfs-tools on Debian and Ubuntu)"),
                                 hosts=", ".join(missing))
        raise OperationError(_("No host with the backup's files answers"))

    @staticmethod
    def _failure(errors):
        errors.seek(0)
        text = errors.read(65536).decode(errors="replace")
        if "no operating system was found" in text:
            return OperationError(_("No operating system was found on the disks: choose a file system"))
        said = [line.partition("error: ")[2] for line in text.splitlines() if "error: " in line]
        return OperationError(_("The files could not be read: %(error)s"), error=(said[-1] if said else text.strip()[-300:] or "?")[:500])

    def _output(self, system, *command):
        process, first, errors = self._start(system, *command)
        rest = process.stdout.read()
        with errors:
            if process.wait() == LATE:
                raise OperationError(_("The host took too long to open the backup"))
            if process.returncode:
                raise self._failure(errors)
        return (first + rest).decode("utf-8", errors="replace")

    def systems(self):
        """[(device, type)] of what can be mounted."""
        found = [match.groups() for line in self._output(None, "list-filesystems").splitlines() if (match := SYSTEM.match(line))]
        return [(device, kind) for device, kind in found if kind not in ("swap", "unknown")]

    def folder(self, system, path):
        entries = []
        for line in self._output(system, "ll", path).splitlines():
            match = ENTRY.match(line)
            if not match or match[1] not in "d-l":
                continue
            name, _arrow, target = match[4].partition(" -> ") if match[1] == "l" else (match[4], "", "")
            if name not in (".", "..") and "\ufffd" not in name:
                entries.append(Entry(name, match[1], int(match[2]), match[3], target))
        return sorted(entries, key=lambda entry: (entry.kind != "d", entry.name.casefold()))[:MOST]

    def stream(self, system, path, folder=False):
        """The file's bytes, or the folder's as .tar.gz, in parts; an error is raised before the first, one later cuts them short."""
        process, first, errors = self._start(system, *(("tar-out", path, "-", "compress:gzip") if folder else ("download", path, "-")), limit=DOWNLOAD)
        if not first and process.wait():
            with errors:
                raise self._failure(errors)

        def parts():
            try:
                yield first
                while part := process.stdout.read1(CHUNK):
                    yield part
                if process.wait():
                    raise OperationError(_("The files could not be read: %(error)s"), error=path)  # the download ends as broken, not as whole
            finally:
                process.stdout.close()
                process.kill()
                process.wait()
                errors.close()
        return parts()
