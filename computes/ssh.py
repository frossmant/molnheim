"""SSH identity selection shared by OpenSSH, diagnostics and SFTP."""
import os
import re
import subprocess
from pathlib import Path

from django.core.exceptions import ValidationError

from computes.validators import validate_hostname


def parse(value, variable="MOLNHEIM_COMPUTES"):
    """[(name, hostname)] of MOLNHEIM_COMPUTES; ValueError for an entry that is not name=address."""
    pairs = []
    for entry in (value or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        name, sep, hostname = entry.partition("=")
        if not sep or not name.strip() or not hostname.strip():
            raise ValueError(f"{variable}: expected a name=value pair")
        pairs.append((name.strip(), hostname.strip()))
    return pairs


def identities(env):
    """Map host addresses to validated SSH key filenames."""
    shared = env.get("MOLNHEIM_COMPUTES_KEY", "").strip()
    overrides = parse(env.get("MOLNHEIM_COMPUTES_KEYS"), "MOLNHEIM_COMPUTES_KEYS")
    if not shared and not overrides:
        return {}
    keys = dict(overrides)
    hosts = parse(env.get("MOLNHEIM_COMPUTES"))
    if len(keys) != len(overrides) or len(dict(hosts)) != len(hosts):
        raise ValueError("Duplicate compute name in SSH configuration")
    if not hosts or keys.keys() - dict(hosts).keys():
        raise ValueError("SSH key mappings require matching names in MOLNHEIM_COMPUTES")
    result = {}
    addresses = set()
    for name, address in hosts:
        validate_hostname(address)
        if address.lower() in addresses:
            raise ValueError("Duplicate address in MOLNHEIM_COMPUTES")
        addresses.add(address.lower())
        filename = keys.get(name, shared)
        if not filename:
            continue
        if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", filename):
            raise ValueError("SSH keys must be filenames inside config/ssh")
        result[address.lower()] = filename
    return result


def ssh_config(env, folder, *, repair=True):
    rules = []
    checked = set()
    for address, filename in identities(env).items():
        key = folder / filename
        if key not in checked:
            if key.is_symlink() or not key.is_file():
                raise ValueError(f"Missing or unsafe private key for {address} in config/ssh")
            if repair:
                key.chmod(0o600)
            elif key.stat().st_mode & 0o077 or key.stat().st_uid != os.getuid():
                raise ValueError(f"Unsafe permissions on {filename}")
            result = subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", key],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if result.returncode:
                raise ValueError(f"Need a valid non-interactive SSH private key for {address}")
            checked.add(key)
        rules.append(f"Match localuser www-data host {address}\n    IdentitiesOnly yes\n"
                     f"    IdentityFile /srv/molnheim/config/ssh/{filename}\n")
    return "".join(rules) + "Host *\n" if rules else ""


def identity(address, folder=None):
    """Read the OpenSSH fingerprint without returning key material."""
    folder = folder or Path.home() / ".ssh"
    try:
        key = identities(os.environ).get(address.lower(), "id_ed25519")
    except (ValueError, ValidationError):
        return {}
    path = folder / key
    result = {"name": key}
    if not path.is_symlink() and path.is_file():
        try:
            info = subprocess.run(["ssh-keygen", "-lf", path, "-E", "sha256"], capture_output=True,
                                  text=True, timeout=3, stdin=subprocess.DEVNULL)
            if info.returncode == 0:
                result["fingerprint"] = info.stdout.split()[1]
        except (OSError, IndexError, subprocess.TimeoutExpired):
            pass
    return result


def trusted_host(address, login):
    """Authenticate against the operator's known_hosts before registering a host."""
    args = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=5", "-o", "ControlPath=none"]
    if login:
        args.extend(["-l", login])
    try:
        return subprocess.run([*args, "--", address, "true"], timeout=8, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False
