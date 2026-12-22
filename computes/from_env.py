"""KVM hosts from the environment, for Docker and other setups configured by environment
variables: after each migrate, the SSH computes named in MOLNHEIM_COMPUTES that the panel
does not have yet are added. One already there (by name or address) is left as it is: the panel
is where computes are changed unless MOLNHEIM_COMPUTES_SYNC is enabled.

    MOLNHEIM_COMPUTES=kvm01=192.0.2.11,kvm02=192.0.2.12   name=address, comma-separated
    MOLNHEIM_COMPUTES_LOGIN=root                          the SSH login (default root)

The panel reaches them over SSH with its own key (the web server user's ~/.ssh).
"""

import os
from computes.ssh import parse, ssh_config, trusted_host
from pathlib import Path

from django.core.exceptions import ValidationError

from computes.validators import validate_hostname, validate_login

CONN_SSH = 2  # vrtManager.connection.CONN_SSH, without importing libvirt here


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
        existing = Compute.objects.filter(name=name).first()
        if existing and os.getenv("MOLNHEIM_COMPUTES_SYNC", "").lower() in ("true", "1"):
            sync_host(existing, hostname, login)
        if existing or Compute.objects.filter(hostname__iexact=hostname).exists():
            continue
        try:
            validate_hostname(hostname)
        except ValidationError:
            print(f"* MOLNHEIM_COMPUTES: {name}={hostname} skipped: not an IPv4 address or host name")
            continue
        if os.getenv("MOLNHEIM_REQUIRE_HOST_KEY") == "1" and not trusted_host(hostname, login):
            print(f"Skipped {name}: verify the host fingerprint in config/ssh/known_hosts and the SSH login")
            continue
        Compute.objects.create(name=name, hostname=hostname, login=login, password="", type=CONN_SSH)
        print(f"\033[1m* \033[92mAdding compute '{name}' ({login}@{hostname}, SSH)\033[0m")


def sync_host(existing, hostname, login):
    """Only update a verified SSH endpoint. Never reassign a known host UUID."""
    from computes.models import Compute
    from computes.utils import hosts_lock

    validate_hostname(hostname)
    with hosts_lock(existing):
        current = Compute.objects.get(pk=existing.pk)
        if current.type != CONN_SSH or current.name != existing.name:
            return
        if (current.hostname, current.login) == (hostname, login):
            return
        if Compute.objects.exclude(pk=current.pk).filter(hostname__iexact=hostname).exists():
            raise ValidationError("Compute address is already in use")
        original = current.host_uuid
        current.hostname, current.login = hostname, login
        current.full_clean()
        if not current.host_uuid or (original and original != current.host_uuid):
            raise ValidationError("Could not verify the configured SSH host identity")
        current.last_connected = None
        current.save(update_fields=["hostname", "login", "host_uuid", "last_connected"])
        print(f"Updated SSH endpoint for {current.name}")


if __name__ == "__main__":
    print(ssh_config(os.environ, Path("config/ssh")), end="")
