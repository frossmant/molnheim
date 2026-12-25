"""Container administration that needs the Django configuration."""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from appsettings.integrity import verify
from appsettings.management.commands.backup import PREFIX
from computes.models import Compute


class Command(BaseCommand):
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["maintenance", "hosts-list", "hosts-test", "hosts-hardware", "backup-list", "backup-verify"])
        parser.add_argument("name", nargs="?")

    def handle(self, action, name=None, **options):
        if name and action not in ("hosts-test", "hosts-hardware"):
            raise CommandError("Unexpected argument")
        if action == "maintenance":
            from operations.jobs import system_run
            with system_run("Database maintenance"), connection.cursor() as cursor:
                if connection.vendor == "sqlite":
                    cursor.execute("PRAGMA optimize=0x10002")
                elif connection.vendor == "postgresql":
                    cursor.execute("SET lock_timeout = '5s'")
                    cursor.execute("SET statement_timeout = '10min'")
                    cursor.execute("ANALYZE (SKIP_LOCKED)")
                else:
                    raise CommandError("Unsupported database")
            return "Database maintenance complete"
        if action.startswith("backup-"):
            folders = (p for p in (settings.BASE_DIR / "backups").glob(PREFIX + "*")
                       if not p.is_symlink() and p.is_dir())
            copies = sorted(folders, key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
            if action == "backup-list":
                for path in copies:
                    self.stdout.write(str(path))
                return
            if not copies:
                raise CommandError("No panel backups found")
            verify(copies[0])
            return f"Backup checksums OK: {copies[0]}"
        hosts = Compute.objects.order_by("name")
        if name:
            hosts = hosts.filter(name=name)
        if action == "hosts-hardware":
            from computes.hardware import enabled
            from instances.dashboard import latest
            chosen = [host for host in latest() if enabled(host) and (not name or host.name == name)]
            if not chosen:
                raise CommandError("No matching SSH host has its hardware read: turn it on under Settings, Monitoring")
            for host in chosen:
                data = host.sample.hardware if host.sample else {}
                self.stdout.write(f"{host.name}  {host.sample.at if host.sample else 'No sample'}")
                if not host.fresh or not data:
                    self.stdout.write("No recent readings")
                    continue
                if data.get("error"):
                    self.stdout.write(data["error"])
                for fault in data.get("faults", []):
                    self.stdout.write(f"  Warning: {fault}")
                for _what, text in data.get("problems", []):
                    self.stdout.write(f"  Warning: {text}")
                for key, value in data.get("controller", {}).items():
                    self.stdout.write(f"  {key}  {value}")
                for r in data.get("readings", []):
                    value = "" if r["value"] is None else f"  {r['value']} {r['unit']}"
                    self.stdout.write(f"  {r['name']}{value}  {r['status']}")
            return
        failed = 0
        for host in hosts:
            row = f"{host.name}  {host.hostname}"
            if action == "hosts-test":
                online = host.status
                row += "  online" if online else "  unreachable"
                failed += int(not online)
            self.stdout.write(row)
        if not hosts and action == "hosts-test":
            raise CommandError("No matching hosts")
        if failed:
            raise CommandError(f"{failed} host(s) unreachable")
