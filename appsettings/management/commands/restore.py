# Modified for Molnheim.
"""Restore trusted SQLite panel backups with the panel stopped."""
import os
import sqlite3
import tarfile
import tempfile
from contextlib import closing
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connections

from molnheim.data_lock import lock
from appsettings.integrity import MANIFEST, verify

FILES = {"db.sqlite3", "db.sqlite3-shm", "db.sqlite3-wal", "db.sqlite3-journal", "secret_key",
         "node_id", "local_settings.py", "admin_password", "setup_token", "setup.json"}
FOLDERS = {"ssh", "pki", "ca", "tls"}


def restore(data, archive, config):
    try:
        fd = lock(data, exclusive=True)
    except BlockingIOError:
        raise CommandError("Stop Gunicorn and the job worker before restoring.") from None
    try:
        with tempfile.TemporaryDirectory(dir=data) as tmp, tempfile.TemporaryDirectory(dir=config) as cfg:
            stage = Path(tmp)

            def location(name):
                return (data, stage) if name.startswith("db.sqlite3") else (config, Path(cfg))

            with tarfile.open(archive, "r:*") as source:
                for member in source:
                    path = Path(member.name)
                    if path.is_absolute() or ".." in path.parts or not (member.isfile() or member.isdir()):
                        raise CommandError("Unsafe path or link in backup.")
                    if not path.parts:
                        continue
                    if path.parts[0] in FOLDERS or (str(path) in FILES | {MANIFEST, "commit"} and member.isfile()):
                        source.extract(member, location(path.parts[0])[1], filter="data")
            if (Path(cfg) / MANIFEST).exists():
                verify(Path(cfg), stage)
            db = stage / "db.sqlite3"
            if not db.is_file() or db.stat().st_size == 0:
                raise CommandError("Expected a SQLite backup at the archive root.")
            with closing(sqlite3.connect(db)) as conn:
                if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise CommandError("Database integrity check failed.")
                conn.execute("SELECT id FROM django_migrations LIMIT 1")
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            for suffix in ("-wal", "-shm", "-journal"):
                (stage / ("db.sqlite3" + suffix)).unlink(missing_ok=True)
            if not (Path(cfg) / "secret_key").is_file() and not (os.getenv("SECRET_KEY") or os.getenv("MOLNHEIM_SECRET_KEY")):
                raise CommandError("No secret key in backup or environment.")
            previous = {folder: Path(tempfile.mkdtemp(prefix="before-restore-", dir=folder))
                        for folder in (data, config)}
            moved = []
            installed = []
            try:
                for name in sorted(FILES | FOLDERS):
                    folder, staging = location(name)
                    dest = folder / name
                    new = staging / name
                    if not new.exists() and name in {"ca", "tls"}:
                        continue
                    if dest.is_symlink() or dest.is_mount():
                        raise CommandError(f"Unexpected link or mount at {name}")
                    if dest.exists():
                        dest.rename(previous[folder] / name)
                        moved.append(name)
                    if new.exists():
                        new.rename(dest)
                        installed.append(name)
            except BaseException:
                for name in reversed(installed):
                    folder, staging = location(name)
                    (folder / name).rename(staging / name)
                for name in moved:
                    folder, _ = location(name)
                    (previous[folder] / name).rename(folder / name)
                raise
            return previous
    except (OSError, sqlite3.Error, tarfile.TarError) as exc:
        raise CommandError(f"Restore failed: {exc}") from exc
    finally:
        os.close(fd)


class Command(BaseCommand):
    help = "Restore a trusted .tar or .tar.gz into a stopped SQLite installation."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("archive")

    def handle(self, archive, **options):
        if settings.DATABASES["default"]["ENGINE"] != "django.db.backends.sqlite3":
            raise CommandError("Use pg_restore for PostgreSQL.")
        connections.close_all()
        saved = restore(settings.BASE_DIR / "data", archive, settings.BASE_DIR / "config")
        self.stdout.write(f"Previous files saved in {', '.join(map(str, saved.values()))}")
