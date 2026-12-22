"""KVM hosts from the environment, for Docker and other setups configured by environment
variables: after each migrate, the SSH computes named in WEBVIRTCLOUD_COMPUTES that the panel
does not have yet are added. One already there (by name or address) is left as it is: the panel
is where computes are changed.

    WEBVIRTCLOUD_COMPUTES=kvm01=192.0.2.11,kvm02=192.0.2.12   name=address, comma-separated
    WEBVIRTCLOUD_COMPUTES_LOGIN=root                          the SSH login (default root)

The panel reaches them over SSH with its own key (the web server user's ~/.ssh).
"""

import os

from django.core.exceptions import ValidationError

from computes.validators import validate_hostname, validate_login

CONN_SSH = 2  # vrtManager.connection.CONN_SSH, without importing libvirt here


def parse(value):
    """[(name, hostname)] of WEBVIRTCLOUD_COMPUTES; ValueError for an entry that is not name=address."""
    pairs = []
    for entry in (value or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        name, sep, hostname = entry.partition("=")
        if not sep or not name.strip() or not hostname.strip():
            raise ValueError(f"WEBVIRTCLOUD_COMPUTES: {entry!r} is not name=address")
        pairs.append((name.strip(), hostname.strip()))
    return pairs


def add_computes(sender, **kwargs):
    """post_migrate: the computes of WEBVIRTCLOUD_COMPUTES the panel does not have yet."""
    value = os.environ.get("WEBVIRTCLOUD_COMPUTES", "")
    if not value.strip() or kwargs.get("plan") is None:  # flush (tests) sends plan=None
        return
    from computes.models import Compute

    login = os.environ.get("WEBVIRTCLOUD_COMPUTES_LOGIN", "").strip() or "root"
    try:
        pairs = parse(value)
        validate_login(login)
    except (ValueError, ValidationError) as err:
        print(f"* WEBVIRTCLOUD_COMPUTES not used: {err}")
        return
    for name, hostname in pairs:
        if Compute.objects.filter(name=name).exists() or Compute.objects.filter(hostname=hostname).exists():
            continue
        try:
            validate_hostname(hostname)
        except ValidationError:
            print(f"* WEBVIRTCLOUD_COMPUTES: {name}={hostname} skipped: not an IPv4 address or host name")
            continue
        Compute.objects.create(name=name, hostname=hostname, login=login, password="", type=CONN_SSH)
        print(f"\033[1m* \033[92mAdding compute '{name}' ({login}@{hostname}, SSH)\033[0m")
