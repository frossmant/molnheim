"""Container preflight and diagnostics. Never echo environment values."""
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.core.exceptions import ImproperlyConfigured, ValidationError

from computes.ssh import parse, ssh_config
from computes.validators import validate_hostname, validate_login
from molnheim.environment import apply_aliases


def validate(env):
    apply_aliases(dict(env))
    for key, limit in {"CPU_THRESHOLD": 100, "MEMORY_THRESHOLD": 100, "STORAGE_THRESHOLD": 100,
                       "TEMPERATURE_THRESHOLD": 150, "CERT_WARNING_DAYS": 365, "PORT": 65535, "HTTPS_PORT": 65535, "DB_PORT": 65535, "EMAIL_PORT": 65535,
                       "STATE_POLL_SECONDS": 3600, "FLEET_POLL_SECONDS": 3600,
                       "LOG_SIZE_MB": 4096, "LOG_FILES": 100, "DAILY_BACKUP_KEEP": 3650, "BACKUP_KEEP": 3650, "TLS_DAYS": 3650}.items():
        name = "MOLNHEIM_" + key
        value = env.get(name, "1")
        if not value.isascii() or not value.isdigit() or len(value) > 5 or not 1 <= int(value) <= limit:
            raise ValueError(f"{name} must be between 1 and {limit}")
    for key in ("COMPUTES_SYNC", "BACKUPS_ENABLED", "MAINTENANCE_ENABLED", "TLS", "TLS_AUTO_RENEW"):
        if env.get("MOLNHEIM_" + key, "0") not in ("true", "false", "0", "1"):
            raise ValueError(f"MOLNHEIM_{key} must be true, false, 1 or 0")
    if zone := env.get("MOLNHEIM_TIMEZONE"):
        try:
            ZoneInfo(zone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Invalid MOLNHEIM_TIMEZONE") from None
    hosts = parse(env.get("MOLNHEIM_COMPUTES"))
    if len(dict(hosts)) != len(hosts) or len({addr.lower() for _, addr in hosts}) != len(hosts):
        raise ValueError("Duplicate compute name or address")
    validate_login(env.get("MOLNHEIM_COMPUTES_LOGIN") or "root")
    if len(env.get("MOLNHEIM_COMPUTES_LOGIN", "")) > 32:
        raise ValueError("MOLNHEIM_COMPUTES_LOGIN exceeds 32 characters")
    for name, addr in hosts:
        validate_hostname(addr)
        if max(len(name), len(addr)) > 64:
            raise ValueError("Compute name or address exceeds 64 characters")
    for addr in env.get("MOLNHEIM_READ_ONLY_HOSTS", "").split(","):
        if addr.strip():
            validate_hostname(addr.strip())


def check_storage(preflight):
    for folder in map(Path, ("data", "config", "runtime-logs", "backups")):
        free = shutil.disk_usage(folder).free // (1024 * 1024)
        if free < 64:
            raise ValueError(f"{folder} has less than 64 MiB free")
        if not preflight:
            info = folder.stat()
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700 or not os.access(folder, os.R_OK | os.W_OK | os.X_OK):
                raise ValueError(f"Expected a writable www-data directory with mode 0700 at {folder}")
            print(f"{folder}: {free} MiB free, permissions OK")


def doctor(preflight):
    print("Molnheim", Path("VERSION").read_text().strip(), "revision", Path("REVISION").read_text().strip())
    validate(os.environ)
    check_storage(preflight)
    if preflight:
        return
    folder = Path("config/ssh")
    ssh_config(os.environ, folder, repair=False)
    if (folder / "id_ed25519").exists():
        ssh_config({"MOLNHEIM_COMPUTES": "default=localhost", "MOLNHEIM_COMPUTES_KEY": "id_ed25519"}, folder, repair=False)
    print("Configuration and SSH identities OK")
    subprocess.run([sys.executable, "manage.py", "check"], check=True)


if __name__ == "__main__":
    try:
        doctor("--preflight" in sys.argv)
    except ValidationError:
        sys.exit("Invalid compute hostname or login")
    except (ValueError, OSError, ImproperlyConfigured, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
