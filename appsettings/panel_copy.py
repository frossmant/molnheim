"""A second place for the panel's own backup: the newest is copied into a backup target, packed and encrypted with a password that the administrator keeps.
openssl opens it, so that nothing of the panel is needed to get it back:
openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -md sha256 -in FILE -out restore.tar.gz"""
import hashlib
import logging
import os
import re
import tarfile
import time
import zlib
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from cryptography.hazmat.primitives import hashes, padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from django.utils.translation import gettext_noop
from libvirt import libvirtError

from operations.alerts import alert
from operations.utils import said, say
from vrtManager.util import OperationError

from .archive_test import trial
from .models import PanelBackup

logger = logging.getLogger(__name__)
ROUNDS = 600_000
OPEN_EVERY = 30 * 86400  # seconds between two times that a copy is opened and tested; the first one is at once
AGAIN = 3600  # seconds until a copy that failed is tried again
NAME = re.compile(r"molnheim-panel-\d{8}-\d{6}\.tar\.gz\.enc")
MOST = 1 << 30  # bytes: it is packed in memory


def pack(folder, password):
    """The backup as a .tar.gz, as openssl enc writes it with a password."""
    whole = BytesIO()
    with tarfile.open(fileobj=whole, mode="w:gz") as archive:
        for path in sorted(folder.iterdir()):
            archive.add(path, arcname=path.name)
    salt = os.urandom(8)
    made = PBKDF2HMAC(hashes.SHA256(), 48, salt, ROUNDS).derive(password.encode())
    padder, cipher = padding.PKCS7(128).padder(), Cipher(algorithms.AES(made[:32]), modes.CBC(made[32:])).encryptor()
    return b"Salted__" + salt + cipher.update(padder.update(whole.getvalue()) + padder.finalize()) + cipher.finalize()


def unpack(data, password, to):
    """What pack made, into a folder; ValueError when the password or the file is another."""
    if data[:8] != b"Salted__":
        raise ValueError("no copy of a backup")
    made = PBKDF2HMAC(hashes.SHA256(), 48, data[8:16], ROUNDS).derive(password.encode())
    decryptor, unpadder = Cipher(algorithms.AES(made[:32]), modes.CBC(made[32:])).decryptor(), padding.PKCS7(128).unpadder()
    whole = unpadder.update(decryptor.update(data[16:]) + decryptor.finalize()) + unpadder.finalize()
    with tarfile.open(fileobj=BytesIO(whole), mode="r:gz") as archive:
        archive.extractall(to, filter="data")


def named(folder):
    return folder.name.replace("molnheim-backup-", "molnheim-panel-") + ".tar.gz.enc"


def _reach(target):
    """(connection, storage pool) of the target, through a host that answers."""
    from vrtManager.backup import target_pool
    from vrtManager.connection import wvmConnect

    place = next((row for row in target.pools.select_related("compute").order_by("compute__name") if row.compute.status is True), None)
    if place is None:
        raise OperationError(gettext_noop("No host of the backup target %(target)s answers"), target=target.name)
    conn = wvmConnect(place.compute.hostname, place.compute.login, place.compute.type)
    return conn, target_pool(conn, place.pool, place.pool_uuid)


def _put(target, folder, password, keep):
    """Writes the copy; {size, sum} of it, by which it is known again: the encryption alone does not tell a changed file."""
    from vmbackups.jobs import _owner
    from vrtManager.backup import put_file, remove_files

    if sum(path.stat().st_size for path in folder.rglob("*") if path.is_file()) > 4 * MOST:
        raise OperationError(gettext_noop("The panel's backup is too large to copy this way."))
    conn, pool = _reach(target)
    data = pack(folder, password)
    put_file(conn, pool, named(folder), data, _owner(), "0600")
    pool.refresh(0)
    remove_files(pool, sorted(name for name in pool.listVolumes() if NAME.fullmatch(name))[:-keep])
    return {"size": len(data), "sum": hashlib.sha256(data).hexdigest()}


def _open(target, name, password, written):
    """Reads the copy back as it lies there, opens it with the password and tests what is in it: why it would not do, or []."""
    from vrtManager.backup import get_file

    other = say(gettext_noop("The copy is not the one the panel wrote."))
    conn, pool = _reach(target)
    # its size first: it is read into memory, and whoever runs the target could have put anything there
    if pool.storageVolLookupByName(name).info()[1] > written.get("size", 4 * MOST):
        return other
    data = get_file(conn, pool, name)
    if written.get("sum") and hashlib.sha256(data).hexdigest() != written["sum"]:
        return other
    with TemporaryDirectory(prefix="molnheim-copy-") as folder:
        try:
            unpack(data, password, folder)
        except (ValueError, EOFError, OSError, tarfile.TarError, zlib.error):
            return say(gettext_noop("The copy cannot be opened with its password."))
        return trial(Path(folder))["wrong"]


def run(folder, keep):
    """Copies the backup, if a second place is set and has not got it. What fails is kept and told once; the backup itself is good."""
    from vmbackups.models import BackupTarget

    row = PanelBackup.objects.get(pk=1)
    kept = row.copy
    there = kept.get("name") == folder.name
    if not kept.get("target") or there and kept.get("opened", 0) > time.time() - OPEN_EVERY or kept.get("tried", 0) > time.time() - AGAIN and kept.get("error"):
        return
    error, opened, written = [], {}, {key: kept[key] for key in ("size", "sum") if there and key in kept}
    try:
        if not row.copy_password:
            error = say(gettext_noop("The password for the copies cannot be read: write it anew."))
        elif (target := BackupTarget.objects.filter(pk=kept["target"]).first()) is None:
            error = say(gettext_noop("The backup target of the copies is gone."))
        else:
            if not there:
                written = _put(target, folder, row.copy_password, keep)
            if kept.get("opened", 0) <= time.time() - OPEN_EVERY:
                error = _open(target, named(folder), row.copy_password, written)
                opened = {} if error else {"opened": time.time()}
    except libvirtError as err:
        error = said(err)
    except Exception:
        logger.exception("copying the panel's backup failed")
        error = say(gettext_noop("The panel failed unexpectedly; its log has the details."))
    now = time.time()
    # not over what an administrator chose meanwhile
    row = PanelBackup.objects.get(pk=1)
    if row.copy.get("target") != kept["target"]:
        return
    row.copy = {**row.copy, "tried": now, "error": error, **written, **opened, **({"name": ""} if error else {"name": folder.name, "at": kept["at"] if there else now})}  # one that failed is written anew
    row.save(update_fields=["copy"])
    if bool(error) != bool(kept.get("error")):
        alert(say(gettext_noop("Copy of the panel's backup")), error or say(gettext_noop("It is copied again.")), event="backup.failed", resolved=not error, path="/backups/panel/")
