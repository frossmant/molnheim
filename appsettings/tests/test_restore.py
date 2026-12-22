# Modified for Molnheim.
import os
import sqlite3
import tarfile
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from django.core.management.base import CommandError

from appsettings.management.commands.restore import restore
from molnheim.data_lock import lock


class RestoreTests(TestCase):
    def test_locked_then_restore(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = root / "data"
            data.mkdir()
            config = root / "config"
            config.mkdir()
            (config / "secret_key").write_text("current")
            (root / "secret_key").write_text("saved")
            with closing(sqlite3.connect(root / "db.sqlite3")) as db:
                db.execute("create table django_migrations(id integer)")
            archive = root / "backup.tar.gz"
            with tarfile.open(archive, "w:gz") as out:
                for name in ("db.sqlite3", "secret_key"):
                    out.add(root / name, arcname=name)
            fd = lock(data)
            try:
                with self.assertRaisesRegex(CommandError, "Stop Gunicorn"):
                    restore(data, archive, config)
            finally:
                os.close(fd)
            old = restore(data, archive, config)
            self.assertEqual((old[config] / "secret_key").read_text(), "current")
            self.assertEqual((config / "secret_key").read_text(), "saved")

    def test_unsafe_archive(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "backup.tar"
            with tarfile.open(path, "w") as out:
                out.addfile(tarfile.TarInfo("../bad"))
            with self.assertRaisesRegex(CommandError, "Unsafe"):
                restore(Path(tmp), path, Path(tmp))
