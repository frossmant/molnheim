"""Whether a backup of the panel would do when it is needed: its files are whole, its database opens and is of this version or an earlier one, and its
own key reads the passwords in it. Nothing is restored, and nothing of the panel is touched."""
import sqlite3
import subprocess
from contextlib import closing

from django.conf import settings
from django.core.management.base import CommandError
from django.db.migrations.loader import MigrationLoader
from django.utils import timezone
from django.utils.translation import gettext_noop

from molnheim import sealed
from operations.utils import say

from .integrity import verify
from .models import PanelBackup

COUNTED = {"hosts": "computes_compute", "vms": "instances_instance", "users": "auth_user"}


def _database(path, found):
    # immutable: opened where it is, without a journal beside it
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            return say(gettext_noop("Its database is damaged."))
        made = set(conn.execute("SELECT app, name FROM django_migrations"))
        # what a squashed or removed app left behind is not of a newer version
        known = MigrationLoader(None)
        newer = [name for app, name in made if app in known.migrated_apps and (app, name) not in known.disk_migrations and name > max(one for its, one in known.disk_migrations if its == app)]
        if newer:
            return say(gettext_noop("It was made by a newer version of the panel than this one."))
        for key, table in COUNTED.items():
            found[key] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        if not found["users"]:
            return say(gettext_noop("Nobody could sign in: it has no user."))
        return _passwords(conn, (path.parent / "secret_key").read_text().strip(), found)


def _passwords(conn, key, found):
    other = lost = 0
    for model, field in sealed.fields():
        try:
            rows = conn.execute(f'SELECT "{field.column}" FROM "{model._meta.db_table}"').fetchall()
        except sqlite3.OperationalError:
            continue  # of an earlier version, without it
        for (stored,) in rows:
            if stored and stored.startswith(sealed.MARK) and not sealed.opens(stored, key):
                if sealed.opens(stored, settings.PASSWORD_KEY):
                    other += 1
                else:
                    lost += 1
    if other:
        found["notes"] += say(gettext_noop("Its passwords need MOLNHEIM_PASSWORD_KEY, which is not in the backup. Keep a copy of it elsewhere."))
    if lost:
        return say(gettext_noop("%(count)s passwords in it cannot be read with its key."), count=lost)
    return []


def trial(folder):
    """{name, at, wrong, notes, hosts, vms, users} of one backup."""
    found = {"name": folder.name, "at": timezone.now().timestamp(), "wrong": [], "notes": []}
    try:
        verify(folder)
        if not (folder / "secret_key").is_file():
            found["wrong"] = say(gettext_noop("It has no secret key."))
        elif (folder / "db.sqlite3").is_file():
            found["wrong"] = _database(folder / "db.sqlite3", found)
        elif (folder / "db.pgdump").is_file():
            listed = subprocess.run(["pg_restore", "--list", str(folder / "db.pgdump")], capture_output=True, text=True, timeout=300)
            if listed.returncode or " TABLE DATA " not in listed.stdout or COUNTED["hosts"] not in listed.stdout:
                found["wrong"] = say(gettext_noop("Its database is damaged."))
        else:
            found["wrong"] = say(gettext_noop("It has no database: back that up with its own tools."))
        if not found["wrong"] and not any((folder / "ssh").glob("id_*")):
            found["notes"] += say(gettext_noop("It has no SSH key: the hosts would have to let a new one in."))
    except CommandError:
        found["wrong"] = say(gettext_noop("Its files are not as they were written."))
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
        found["wrong"] = say(gettext_noop("Its database cannot be read."))
    return found


def keep(found):
    PanelBackup.objects.update_or_create(pk=1, defaults={"tested": found})
    return found
