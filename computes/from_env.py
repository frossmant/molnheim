"""KVM hosts from the environment, for Docker and other setups configured by environment
variables: after each migrate, the SSH computes named in MOLNHEIM_COMPUTES that the panel
does not have yet are added. One already there (by name or address) is left as it is: the panel
is where computes are changed.

    MOLNHEIM_COMPUTES=kvm01=192.0.2.11,kvm02=192.0.2.12   name=address, comma-separated
    MOLNHEIM_COMPUTES_LOGIN=root                          the SSH login (default root)

The panel reaches them over SSH with its own key (the web server user's ~/.ssh).
"""

import os
import re
import subprocess
from pathlib import Path

from django.core.exceptions import ValidationError

from computes.validators import validate_hostname, validate_login

CONN_SSH = 2  # vrtManager.connection.CONN_SSH, without importing libvirt here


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


def add_computes(sender, **kwargs):
    """post_migrate: the computes of MOLNHEIM_COMPUTES the panel does not have yet."""
    value = os.environ.get("MOLNHEIM_COMPUTES", "")
    if not value.strip() or kwargs.get("plan") is None:  # flush (tests) sends plan=None
        return
    from computes.models import Compute

    login = os.environ.get("MOLNHEIM_COMPUTES_LOGIN", "").strip() or "root"
    try:
        pairs = parse(value)
        validate_login(login)
    except (ValueError, ValidationError) as err:
        print(f"* MOLNHEIM_COMPUTES not used: {err}")
        return
    for name, hostname in pairs:
        if Compute.objects.filter(name=name).exists() or Compute.objects.filter(hostname=hostname).exists():
            continue
        try:
            validate_hostname(hostname)
        except ValidationError:
            print(f"* MOLNHEIM_COMPUTES: {name}={hostname} skipped: not an IPv4 address or host name")
            continue
        Compute.objects.create(name=name, hostname=hostname, login=login, password="", type=CONN_SSH)
        print(f"\033[1m* \033[92mAdding compute '{name}' ({login}@{hostname}, SSH)\033[0m")


def ssh_config(env, folder):
    """Build OpenSSH rules for the addresses used by libvirt and SSH tools."""
    shared = env.get("MOLNHEIM_COMPUTES_KEY", "").strip()
    overrides = parse(env.get("MOLNHEIM_COMPUTES_KEYS"), "MOLNHEIM_COMPUTES_KEYS")
    if not shared and not overrides:
        return ""
    keys = dict(overrides)
    hosts = parse(env.get("MOLNHEIM_COMPUTES"))
    if len(keys) != len(overrides) or len(dict(hosts)) != len(hosts):
        raise ValueError("Duplicate compute name in SSH configuration")
    if not hosts or keys.keys() - dict(hosts).keys():
        raise ValueError("SSH key mappings require matching names in MOLNHEIM_COMPUTES")
    rules = []
    addresses = set()
    checked = set()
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
        key = folder / filename
        if key not in checked:
            if key.is_symlink() or not key.is_file():
                raise ValueError(f"Missing or unsafe private key for {name} in config/ssh")
            key.chmod(0o600)
            result = subprocess.run(["ssh-keygen", "-y", "-P", "", "-f", key],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if result.returncode:
                raise ValueError(f"Need a valid non-interactive SSH private key for {name}")
            checked.add(key)
        rules.append(f"Match localuser www-data host {address}\n    IdentitiesOnly yes\n"
                     f"    IdentityFile /srv/molnheim/config/ssh/{filename}\n")
    return "".join(rules) + "Host *\n"


if __name__ == "__main__":
    print(ssh_config(os.environ, Path("config/ssh")), end="")
