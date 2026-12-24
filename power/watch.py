"""Reads the UPSes, and decides when their hosts' VMs are shut down."""
from datetime import timedelta

from django.utils import timezone
from django.utils.translation import gettext_noop

from operations.alerts import alert
from operations.utils import said, say
from vrtManager.util import OperationError

from . import nut
from .models import HostPower, Ups

LOST = timedelta(minutes=3)  # unread on battery for that long: its server went down before the hosts
LOST_TOLD = timedelta(minutes=10)
STEADY = timedelta(minutes=2)  # mains that is back for less may go again


def _number(text):
    try:
        return max(0.0, float(text))
    except (TypeError, ValueError):
        return None


def read(ups):
    now = timezone.now()
    try:
        found = nut.variables(ups.server, ups.port, ups.unit)
    except OperationError as error:
        ups.error, ups.lost_since = said(error), ups.lost_since or now
        if not ups.lost_told and now - ups.lost_since >= LOST_TOLD:
            ups.lost_told = True
            alert(say(gettext_noop("UPS %(name)s does not answer"), name=ups.name), said(error), event="ups.lost", path="/power/")
        ups.save()
        return
    if ups.lost_told:
        alert(say(gettext_noop("UPS %(name)s does not answer"), name=ups.name), [], event="ups.lost", resolved=True, path="/power/")
    ups.error, ups.lost_since, ups.lost_told, ups.read_at = [], None, False, now
    ups.status = found["ups.status"][:64]
    ups.charge, ups.load = _number(found.get("battery.charge")), _number(found.get("ups.load"))
    runtime = _number(found.get("battery.runtime"))
    ups.runtime = None if runtime is None else int(runtime)
    flags = ups.status.split()
    if "OB" in flags and ups.battery_since is None:
        ups.battery_since, ups.mains_since = now, None
        lasts = say(gettext_noop("The battery lasts for %(minutes)s minutes more."), minutes=ups.runtime // 60) if ups.runtime else []
        alert(say(gettext_noop("UPS %(name)s runs on battery"), name=ups.name), lasts, event="ups.battery", path="/power/")
    elif "OL" in flags and ups.battery_since is not None:
        ups.battery_since, ups.mains_since = None, now
        alert(say(gettext_noop("UPS %(name)s runs on battery"), name=ups.name), say(gettext_noop("Mains power is back.")), event="ups.battery",
              resolved=True, path="/power/")
    ups.save()


def due(ups, now=None):
    """Whether what it feeds must stop now."""
    now = now or timezone.now()
    if ups.battery_since is None:
        return False
    if ups.lost_since and now - ups.lost_since >= LOST:
        return True
    return bool("LB" in ups.status.split() or ups.after and now - ups.battery_since >= timedelta(minutes=ups.after)
                or ups.left and ups.runtime is not None and ups.runtime <= ups.left * 60)


def upses_of(compute):
    return list(Ups.objects.filter(enabled=True, hosts=compute))


def mains(compute):
    """Whether the host has steady power: from one of its UPSes, when it has several."""
    upses, now = upses_of(compute), timezone.now()
    return not upses or any(ups.battery_since is None and (ups.mains_since is None or now - ups.mains_since >= STEADY) for ups in upses)


def look():
    """Reads each UPS, and sets the hosts that must stop to stopping."""
    hosts = {}
    for ups in Ups.objects.filter(enabled=True):
        read(ups)
        hosts.update({host.pk: host for host in ups.hosts.all()})
    for host in hosts.values():
        if host.read_only or not all(due(ups) for ups in upses_of(host)):
            continue
        row, _new = HostPower.objects.get_or_create(compute=host)
        if row.phase in (HostPower.IDLE, HostPower.STARTING):
            HostPower.objects.filter(pk=row.pk, phase=row.phase).update(
                phase=HostPower.STOPPING, since=timezone.now(), off=False, problems=[], vms=row.vms if row.phase == HostPower.STARTING else [])
            alert(say(gettext_noop("Shutting down the VMs of %(host)s"), host=host.name), say(gettext_noop("Its UPS runs on battery.")),
                  event="ups.shutdown", compute=host, path="/power/")
