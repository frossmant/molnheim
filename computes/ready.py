"""Whether a cluster is ready for the day a host is lost or the power goes: all that this takes, asked now, with what to put right first. Nothing is
changed on any host."""
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

from django.core.exceptions import ValidationError
from django.db import close_old_connections
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from admin.decorators import superuser_only
from operations.utils import say, words
from vrtManager.connection import CONN_SSH

from . import bmc, elsewhere, focus, pool, rescue
from .failover import group_of
from .health import DRIFT
from .models import Cluster
from .remote import ssh

GOOD, LOOK, BAD = "good", "look", "bad"
PARTS = (("hosts", _("Hosts")), ("bmc", _("Switching a lost host off")), ("reach", _("Hosts that check on each other")), ("clock", _("Clocks")), ("room", _("Redundancy and room")),
         ("elsewhere", _("Shared disks and networks")), ("power", _("Power cuts")), ("backup", _("Backups")), ("told", _("Being told")))


def _asked(task):
    try:
        return task()
    finally:
        close_old_connections()


def _clock(host):
    """How many seconds the host's clock is before (-) or after the panel's; None when it cannot be asked."""
    if host.type != CONN_SSH:
        return None
    began = time.time()
    try:
        done = subprocess.run(ssh(host), input=b"date +%s\n", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
        there = int(done.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError, ValidationError):
        return None
    ended = time.time()
    # it counts whole seconds, and the connection took its time: what lies between is no difference
    return there + 1 - began if there + 1 < began else there - ended if there > ended else 0


def _hosts(members, answers):
    for host in members:
        there = reverse("overview", args=[host.pk])
        if not answers["up", host.pk]:
            yield "hosts", BAD, host.name, say(gettext_noop("Does not answer")), there
        elif host.maintenance_since:
            yield "hosts", LOOK, host.name, say(gettext_noop("It is in maintenance: nothing starts on it.")), there
        else:
            yield "hosts", GOOD, host.name, say(gettext_noop("Answers")), ""
        why = answers["bmc", host.pk]
        yield ("bmc", BAD, host.name, why, there) if why else ("bmc", GOOD, host.name, say(gettext_noop("The BMC answers")), "")
        off = answers["clock", host.pk]
        if off is None:
            yield "clock", LOOK, host.name, say(gettext_noop("The clock could not be asked over SSH")), there
        elif abs(off) > DRIFT:
            yield "clock", BAD, host.name, say(gettext_noop("Its clock is %(seconds)s seconds from the panel's. Let both follow a time server."), seconds=round(abs(off))), there
        else:
            yield "clock", GOOD, host.name, say(gettext_noop("The clock agrees with the panel's")), ""


def _reach(members, answers):
    if len(members) < 2:
        yield "reach", BAD, "", say(gettext_noop("The cluster has one host: nothing can start elsewhere.")), ""
        return
    for host in members:
        asked = {peer.name: answers["reach", peer.pk, host.pk] for peer in members if peer.pk != host.pk}
        can, not_ = sorted(name for name, answer in asked.items() if answer), sorted(name for name, answer in asked.items() if answer is False)
        if can:
            yield "reach", GOOD, host.name, say(gettext_noop("These hosts reach it, and can tell whether it is really gone: %(hosts)s"), hosts=", ".join(can)), ""
        elif not_:
            yield "reach", BAD, host.name, say(gettext_noop("These hosts do not reach it, so they would take it for lost: %(hosts)s"), hosts=", ".join(not_)), ""
        else:
            yield "reach", BAD, host.name, say(gettext_noop("No other host can be asked over SSH whether it is really gone.")), ""


def _vms(cluster, members, there):
    alone = sorted(host.name for host in members if not group_of(cluster, host.pk))
    if alone:
        yield "room", LOOK, ", ".join(alone), say(gettext_noop("In no redundancy group: none of its VMs starts elsewhere by itself.")), there
    wrong = pool.conflicts(cluster, members, pool.account(cluster, members))
    for one in wrong:
        # disks that may grow beyond their pool, and VMs that are off, are in nobody's way today
        later = "pool" in one[0]["values"] or "off cannot" in one[0]["text"]
        yield "room", LOOK if later else BAD, "", one, reverse("resources") + there.removeprefix(reverse("availability"))
    if not wrong:
        yield "room", GOOD, "", say(gettext_noop("The hosts have room for all that is promised.")), ""
    redundant = list(focus.restarted(members).order_by("name"))
    if not redundant:
        yield "elsewhere", LOOK, "", say(gettext_noop("No VM is set to start again on another host.")), there
        return
    fine = 0
    for vm in redundant:
        answer = elsewhere.ready(vm)
        if answer:
            fine += 1
        elif answer is None:
            yield "elsewhere", LOOK, vm.name, say(gettext_noop("Not looked at yet: that takes up to half an hour.")), ""
        else:
            why = next(iter(vm.elsewhere["hosts"].values()), None) or say(gettext_noop("No host of the cluster is chosen for it"))
            yield "elsewhere", BAD, vm.name, why, reverse("instances:instance", args=[vm.pk]) + "#options"
    if fine:
        yield "elsewhere", GOOD, "", say(gettext_noop("%(fine)s of %(all)s redundant VMs find their disks and networks on another host."), fine=fine, all=len(redundant)), ""


def _power(members):
    from power.models import StartOrder, Ups

    here = reverse("power:index")
    units = list(Ups.objects.filter(hosts__in=members).distinct().prefetch_related("hosts"))
    fed = {host.pk for ups in units if ups.enabled for host in ups.hosts.all()}
    for ups in units:
        if not ups.enabled:
            yield "power", LOOK, ups.name, say(gettext_noop("It is not watched.")), here
        elif ups.error or not ups.read_at:
            yield "power", BAD, ups.name, ups.error or say(gettext_noop("It was never read.")), here
        elif "RB" in ups.status.split():
            yield "power", BAD, ups.name, say(gettext_noop("Its battery must be replaced.")), here
        else:
            yield "power", GOOD, ups.name, say(gettext_noop("Answers")), ""
    if without := sorted(host.name for host in members if host.pk not in fed):
        yield "power", LOOK, ", ".join(without), say(gettext_noop("No UPS is set: in a power cut the VMs just stop")), here
    if not StartOrder.objects.filter(instance__compute__in=members).exists():
        yield "power", LOOK, "", say(gettext_noop("No VM has a start number: after a power cut only those with autostart start, all at once.")), ""


def _backups(cluster, members):
    from appsettings.panel_backup import trouble
    from instances.chosen import named_few
    from instances.models import Instance

    from . import cover

    vms = cover.rows(list(Instance.objects.filter(compute__in=members, is_template=False).select_related("compute").order_by("name")), cluster)
    there = reverse("protection") + "?" + urlencode({"site": cluster.datacenter, "customer": cluster.customer, "cluster": cluster.name, "show": "backup"})
    without = [vm.name for vm in vms if vm.cover["backup"][0] != cover.GOOD]
    if without:
        yield "backup", BAD, named_few(without), say(gettext_noop("Without a new enough backup or a schedule.")), there
    elif vms:
        yield "backup", GOOD, "", say(gettext_noop("Every VM has a new enough backup.")), ""
    why = trouble()
    yield ("backup", BAD, "Molnheim", why, reverse("vmbackups:panel")) if why else ("backup", GOOD, "Molnheim", say(gettext_noop("The panel's own backup would do.")), "")


def _told():
    from appsettings.settings import app_settings
    from operations.models import NotifyTarget

    if NotifyTarget.objects.filter(enabled=True).exists():
        yield "told", GOOD, "", say(gettext_noop("The panel has somewhere to send its events.")), ""
    else:
        yield "told", LOOK, "", say(gettext_noop("Nobody is told when something happens: there is no notification target.")), reverse("notify:targets")
    if not getattr(app_settings, "HEARTBEAT_URL", ""):
        yield "told", LOOK, "", say(gettext_noop("Nothing outside notices when the panel itself is down.")), reverse("notify:targets")


def check(cluster):
    """Asks everything now, and keeps the answers with the cluster."""
    members = focus.members(cluster)

    def look(host):
        if bmc.known(host):
            bmc.look(host)
        return bmc.trouble(host)

    tasks = {("up", host.pk): lambda host=host: host.status is True for host in members}
    tasks |= {("bmc", host.pk): lambda host=host: look(host) for host in members}
    tasks |= {("clock", host.pk): lambda host=host: _clock(host) for host in members}
    tasks |= {("reach", peer.pk, host.pk): lambda peer=peer, host=host: rescue.reached_by(peer, host) for peer in members for host in members if peer.pk != host.pk}
    with ThreadPoolExecutor(16) as workers:
        answers = dict(zip(tasks, workers.map(_asked, tasks.values())))
    there = reverse("availability") + "?" + urlencode({"site": cluster.datacenter, "customer": cluster.customer, "cluster": cluster.name})
    rows = [list(row) for part in (_hosts(members, answers), _reach(members, answers), _vms(cluster, members, there), _power(members), _backups(cluster, members), _told()) for row in part]
    cluster.readiness = {"at": timezone.now().timestamp(), "rows": rows}
    Cluster.objects.filter(pk=cluster.pk).update(readiness=cluster.readiness)
    return cluster.readiness


@never_cache
@superuser_only
@require_http_methods(["GET", "POST"])
def page(request):
    from . import availability

    navigation, cluster = availability._cluster(request)
    if request.method == "POST":
        check(cluster)
        return redirect(request.get_full_path())
    rows = cluster.readiness.get("rows", [])
    together = {}  # what is the same of several is told once
    for part, state, who, text, url in rows:
        row = together.setdefault(part, {}).setdefault((state, words(text)), {"state": state, "text": words(text), "who": [], "url": url})
        if who:
            row["who"].append((who, url))
    parts = [(title, sorted(together[key].values(), key=lambda row: (BAD, LOOK, GOOD).index(row["state"]))) for key, title in PARTS if key in together]
    return render(request, "computes/readiness.html", {
        **navigation, "cluster": cluster, "parts": parts, "bad": sum(row["state"] == BAD for _title, found in parts for row in found), "look": any(row[1] == LOOK for row in rows),
        "at": timezone.datetime.fromtimestamp(cluster.readiness["at"], timezone.get_current_timezone()) if rows else None})
