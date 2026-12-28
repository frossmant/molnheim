"""How fast a host answers. The monitor times two small questions at each reading (HostSample.answer_ms, lookup_ms), and one that is slow twice in a row is a host
alarm. The host's Diagnostics page times each part of the way by itself, so that it shows which one is slow."""
import socket
import statistics
import subprocess
import threading
import time
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import close_old_connections
from django.utils import timezone
from django.utils.translation import gettext as _
from libvirt import libvirtError

from vrtManager.connection import CONN_SSH

ANSWER, TOO_MUCH, LOOKUP = 1000, 300, 2000  # ms: a slow answer, one that is slow when the cluster's other hosts take a fifth, a slow lookup
WAIT = 15  # seconds for all parts on the Diagnostics page
LONG = 3  # seconds that a VM's start may take in the middle


def timed(ask):
    """ms"""
    start = time.monotonic()
    ask()
    return 1000 * (time.monotonic() - start)


def answer(conn):
    """The ms of one small question over the connection, the middle one of three."""
    return statistics.median(timed(conn.getLibVersion) for _time in range(3))


def lookup(conn):
    """The ms that libvirt on the host takes to tell its name: it looks up its full name, with the host's own resolver."""
    return timed(conn.getHostname)


def peers(host):
    """The ms that the other hosts of its cluster took at their last reading."""
    from instances.models import HostSample

    from .models import Compute

    others = [other.pk for other in Compute.objects.filter(cluster=host.cluster).exclude(pk=host.pk) if host.shares_cluster(other)]
    recent = HostSample.objects.filter(compute__in=others, at__gte=timezone.now() - timedelta(minutes=20), answer_ms__isnull=False).order_by("at")
    return list(dict(recent.values_list("compute", "answer_ms")).values())


def found(host, values, before):
    """{condition: detail} of the alarms of a reading: values: its fields; before: the reading before it, or None. One slow answer alone may be chance."""
    alarms, middle = {}, None

    def slow(ms):
        nonlocal middle
        if ms is None or ms < TOO_MUCH:
            return False
        if ms >= ANSWER:
            return True
        middle = (statistics.median(rows) if (rows := peers(host)) else ms) if middle is None else middle
        return ms >= 5 * middle

    if before and slow(values.get("answer_ms")) and slow(before.answer_ms):
        alarms["slow:answer"] = f"Slow to answer: {values['answer_ms'] / 1000:.1f} s for a small question"
    if before and (values.get("lookup_ms") or 0) >= LOOKUP and (before.lookup_ms or 0) >= LOOKUP:
        alarms["slow:lookup"] = f"Slow name lookup: {values['lookup_ms'] / 1000:.1f} s to find its own name"
    return alarms


def starts(host):
    """(the seconds that the host took for a VM's start, those of the other hosts, how many starts): the middle ones of the last 20, or None for too few."""
    from operations.models import Operation

    mine, theirs = [], []
    rows = Operation.objects.filter(kind="instance.start", state=Operation.SUCCEEDED, started_at__isnull=False, finished_at__gte=timezone.now() - timedelta(days=30))
    for pk, began, ended in rows.order_by("-finished_at").values_list("intent__compute", "started_at", "finished_at")[:500]:
        (mine if pk == host.pk else theirs).append((ended - began).total_seconds())
    if len(mine) < 3:
        return None
    return statistics.median(mine[:20]), statistics.median(theirs[:20]) if len(theirs) > 2 else None, min(20, len(mine))


def _ssh(host):
    from .diagnostics import ssh_args

    if subprocess.run([*ssh_args(host), "true"], stdin=subprocess.DEVNULL, capture_output=True, timeout=WAIT - 1).returncode:
        raise OSError


def measure(host):
    """[{name, ms: None when it failed or took too long, slow, why}]: each part of the way to the host, asked at once."""
    wvm = host.proxy.wvm if host.status is True else None
    parts = []
    if host.type == CONN_SSH:
        parts += [(_("The panel looks up the host's address"), lambda: timed(lambda: socket.getaddrinfo(host.hostname, 22, type=socket.SOCK_STREAM)), 1000,
                   _("The panel's own DNS is slow. Check the DNS servers of the panel's container, or enter the host's IP address.")),
                  (_("Signing in over SSH"), lambda: timed(lambda: _ssh(host)), 3000,
                   _("The host's SSH server often looks up the panel's address: check the host's DNS servers in /etc/resolv.conf, or set UseDNS no in its sshd_config."))]
    if wvm is not None:
        parts += [(_("A small question to libvirt"), lambda: answer(wvm), ANSWER,
                   _("The network or libvirt is slow. Look for a long job on the host, storage that hangs, or a full disk.")),
                  (_("The host looks up its own name"), lambda: lookup(wvm), LOOKUP,
                   _("The host's name lookup is slow. Check the DNS servers in its /etc/resolv.conf, and that /etc/hosts has its own name. Anything on it that looks up a name waits as long, a VM's start too."))]
    done, threads = {}, []

    def ask(number, part):
        try:
            done[number] = part()
        except (OSError, libvirtError, subprocess.SubprocessError, UnicodeError, ValidationError):
            done[number] = None
        finally:
            close_old_connections()

    for number, (_name, part, _limit, _why) in enumerate(parts):
        threads.append(threading.Thread(target=ask, args=(number, part), daemon=True))
        threads[-1].start()
    end = time.monotonic() + WAIT
    for thread in threads:
        thread.join(max(0, end - time.monotonic()))
    rows = []
    for number, (name, _part, limit, why) in enumerate(parts):
        ms, late = done.get(number), number not in done
        rows.append({"name": name, "ms": ms, "late": late, "slow": late or ms is not None and ms >= limit, "why": why, "wait": WAIT})
    return rows
