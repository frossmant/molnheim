# Modified for Molnheim.
import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from operations import jobs, utils
from operations.models import Operation
from operations.utils import words
from django.utils import timezone

from appsettings import archive_test, panel_copy
from appsettings.models import PanelBackup
from appsettings.settings import get_settings

from appsettings.panel_backup import archives
from appsettings.integrity import MANIFEST, checksums, verify

PREFIX = "molnheim-backup-"
CATCH_UP = timedelta(hours=6)  # a daily backup missed at its minute (a restart, a clock change) still runs this long after


def copy_credentials(folder, target, *, skip_links=False):
    """Only save regular files and directories that offline restore accepts."""
    def check(directory, names):
        ignored = []
        for name in names:
            path = Path(directory) / name
            if skip_links and path.is_symlink():
                ignored.append(name)
                continue
            if path.is_symlink() or not (path.is_dir() or path.is_file()):
                raise CommandError(f"Replace the link or special file before backup: {path}")
        return ignored

    shutil.copytree(folder, target, ignore=check, copy_function=shutil.copyfile)


class Command(BaseCommand):
    help = ("Copy the database (sqlite) or dump it (PostgreSQL), the secret key, worker id, local settings and the "
            "SSH keys and TLS certificates of the panel's user into a new directory in backups/, then delete all but the newest --keep backups.")

    def add_arguments(self, parser):
        parser.add_argument("--due", action="store_true", help="Run a requested or scheduled panel backup")
        parser.add_argument("--keep", type=int, default=os.getenv("MOLNHEIM_DAILY_BACKUP_KEEP", "7"), help="number of daily copies to keep")

    def handle(self, *args, keep, **options):
        try:
            self.create(keep, options["due"])
        except Exception:
            from instances.monitoring import event
            try:
                event("Panel backup", "Backup failed. Check container logs and available disk space.", True)
            except Exception:
                # A database failure must not mask the original backup error.
                import logging
                logging.getLogger(__name__).warning("Could not record backup alert")
            raise

    def create(self, keep, due=False):
        if keep < 1:
            raise CommandError("--keep must be at least 1")
        os.umask(0o077)  # the database holds compute passwords and keys
        backups = settings.BASE_DIR / "backups"
        backups.mkdir(mode=0o700, exist_ok=True)
        with open(backups / ".lock", "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if due:
                    return
                raise CommandError("Another backup is running") from None
            if due:
                self.run_due(backups, keep)
                self.copy_elsewhere(backups, keep)
            else:
                with jobs.system_run("Molnheim · CLI", kind="panel.backup") as op:
                    self.stdout.write(str(self.backup(backups, keep)))
                    op.result = {"verified": True, "keep": keep}
                self.copy_elsewhere(backups, keep)

    @staticmethod
    def copy_elsewhere(backups, keep):
        """The newest to the second place, a minute later at most when that was chosen only now."""
        if PanelBackup.objects.filter(pk=1).exclude(copy={}).exists() and (names := archives()):
            get_settings()  # whose the files in a target are; only requests and the worker load them otherwise
            panel_copy.run(backups / names[0], keep)

    def run_due(self, backups, keep):
        now = timezone.localtime()
        row = PanelBackup.objects.filter(pk=1)
        with transaction.atomic():
            schedule, _created = PanelBackup.objects.select_for_update().get_or_create(pk=1)
            scheduled = (schedule.enabled and schedule.scheduling_allowed() and schedule.last_day != now.date()
                         and timedelta() <= now.replace(tzinfo=None) - datetime.combine(now.date(), schedule.daily.replace(second=0))
                         < CATCH_UP)
            op = Operation.objects.select_for_update().filter(
                pk=schedule.job_id, kind="panel.backup", state=Operation.RUNNING).first()
            # Holding the exclusive lock proves a previous running command exited.
            if schedule.status == "running":
                if op:
                    jobs.finish(op, jobs.Outcome(Operation.UNCERTAIN, error=utils.say("Backup process interrupted")))
                row.update(status="failed")
                op = None
            if schedule.requested and schedule.job_id and not op:
                row.update(requested=False, status="failed")
                if not scheduled:
                    return
            if not scheduled and not schedule.requested:
                return
            if not op:
                op = jobs.start_system("Molnheim", kind="panel.backup")
            op.phase = "Copying and verifying panel backup"
            op.save(update_fields=["phase"])
            row.update(status="running", requested=False, started=now, job_id=op.pk,
                       last_day=now.date() if scheduled else schedule.last_day)
        try:
            self.stdout.write(str(self.backup(backups, keep)))
        except Exception as exc:
            with transaction.atomic():
                jobs.fail_system(op, exc)
                row.update(status="failed")
            raise
        with transaction.atomic():
            jobs.finish(op, jobs.Outcome(Operation.SUCCEEDED, result={"verified": True, "keep": keep}))
            row.update(status="done")

    def backup(self, backups, keep):
        name = PREFIX + datetime.now().strftime("%Y%m%d-%H%M%S")
        partial = backups / f".{name}"
        partial.mkdir()
        try:
            self.copy(partial)
            (partial / MANIFEST).write_text(json.dumps(checksums(partial), sort_keys=True))
            verify(partial)
            partial.rename(backups / name)
        except BaseException:
            shutil.rmtree(partial, ignore_errors=True)
            raise
        found = archive_test.keep(archive_test.trial(backups / name))
        if found["wrong"]:
            from instances.monitoring import event

            event("Panel backup", "The new backup did not pass its test: " + words(found["wrong"]), True)
            keep *= 2  # the older ones may be the ones that are needed
        # only after a good backup: a failing one never costs an older one;
        # the partial ones are what a killed run left behind
        # the newest by when they were made, not by name: a name is the local time, which goes back
        # an hour in autumn (and was the panel's zone or UTC as an installation's TZ changed);
        # by name among those of the same time, which a coarse file system clock gives
        made = sorted(backups.glob(PREFIX + "*"), key=lambda path: (path.stat().st_mtime_ns, path.name))
        for old in [*made[:-keep], *backups.glob(f".{PREFIX}*")]:
            shutil.rmtree(old)
        return backups / name

    def copy(self, to):
        database = connection.settings_dict
        if database["ENGINE"] == "django.db.backends.sqlite3":
            # the backup API copies a consistent state while the panel writes
            read_only = Path(database["NAME"]).resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(read_only, uri=True, timeout=30)) as source, \
                    closing(sqlite3.connect(to / "db.sqlite3")) as copy:
                source.backup(copy)
                result = copy.execute("PRAGMA integrity_check").fetchone()[0]
            if result != "ok":
                raise CommandError(f"The copy of the database is damaged: {result}")
        elif database["ENGINE"] == "django.db.backends.postgresql":
            self.dump_postgresql(database, to / "db.pgdump")
        else:
            self.stderr.write("The database is not sqlite and is not in the backup: back it up with its own tools.")
        # the key in use: SECRET_KEY from the environment has no config/secret_key
        (to / "secret_key").write_text(settings.SECRET_KEY + "\n")
        data = settings.BASE_DIR / "config"
        for source in (data / "node_id", data / "local_settings.py", data / "setup.json",
                       data / "setup_token", data / "admin_password"):
            if source.is_file():
                shutil.copyfile(source, to / source.name)
        for name in ("tls", "ca"):
            folder = data / name
            if folder.is_dir():
                copy_credentials(folder, to / name)
        ssh = Path.home() / ".ssh"
        if ssh.is_dir():
            copy_credentials(ssh, to / "ssh", skip_links=True)
        # the TLS client certificates libvirt reads (~/.pki/libvirt)
        pki = Path.home() / ".pki"
        if pki.is_dir():
            copy_credentials(pki, to / "pki")
        if (settings.BASE_DIR / ".git").exists():
            commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=settings.BASE_DIR, capture_output=True, text=True)
            if commit.returncode == 0:
                (to / "commit").write_text(commit.stdout)

    @staticmethod
    def dump_postgresql(database, to):
        """pg_dump's own format, which pg_restore reads; a consistent state while the panel writes."""
        if shutil.which("pg_dump") is None:
            raise CommandError("pg_dump is not installed: install the PostgreSQL client (postgresql-client)")
        # libpq reads the password and the connect timeout from the environment, not the command line
        env = {**os.environ, "PGPASSWORD": database["PASSWORD"], "PGCONNECT_TIMEOUT": "10"}
        dump = subprocess.run(["pg_dump", "--format=custom", f"--file={to}", f"--host={database['HOST']}",
                               f"--port={database['PORT']}", f"--username={database['USER']}", f"--dbname={database['NAME']}"],
                              env=env, capture_output=True, text=True)
        if dump.returncode != 0:
            raise CommandError(f"pg_dump failed: {dump.stderr.strip()}")
