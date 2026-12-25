"""Redundancy groups of a cluster: sides of hosts that stand in for each other (Cluster.redundancy), called A, B and C. With STANDBY the VMs run on A, and
only start on B when they must; with SPREAD they run on both. C is not in every group: it is for disaster recovery, and takes what neither A nor B can.
What the rest of the panel goes by is written when a group is saved: each host's side as its host_group, and where the VMs of a side start again, in
that order, as Cluster.failover."""
from collections import defaultdict

from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from admin.decorators import superuser_only
from logs import audit as log
from logs.audit import audit
from molnheim.middleware import same_origin_referer

from . import focus, spare
from .models import Cluster, Compute

STANDBY, SPREAD = "standby", "spread"
SIDES = ("A", "B", "C (DR site)")  # C, the disaster recovery site, only takes VMs of lost hosts and crashed ones
MOST = 20  # groups of a cluster


def label(group, side):
    """What a side is called where hosts are named: rules, Health."""
    return f"{group['name']}: {SIDES[side]}"


def derive(groups):
    """({host: its side's label}, Cluster.failover)"""
    names, failover = {}, {}
    for group in groups:
        labels = [label(group, side) for side in range(len(group["sides"]))]
        for side, called in enumerate(labels):
            names |= dict.fromkeys(group["sides"][side]["hosts"], called)
            failover[called] = [*([called] if group["same"] else []), *(other for other in labels if other != called)]
    return names, failover


def lost_with(cluster, host):
    """(the hosts of its side, those of A and B when a C can take over, whether it is to by itself)"""
    for group in cluster.redundancy:
        sides = [side["hosts"] for side in group["sides"]]
        for pks in sides:
            if host.pk in pks:
                return set(pks), {*sides[0], *sides[1]} if len(sides) > 2 and pks is not sides[2] else set(), bool(group.get("both"))
    return {host.pk}, set(), False


def _write(cluster, groups, renamed=None):
    """Keeps the groups, and the rules that name their sides in step. A rule that named nothing else goes: an "only" without a host would allow none."""
    _names, failover = derive(groups)
    Cluster.objects.filter(pk=cluster.pk).update(redundancy=groups, failover=failover)
    for rule in cluster.apart_rules.all():
        now = [name for name in ((renamed or {}).get(name, name) for name in rule.groups) if name in failover]
        if rule.groups and not now and not rule.hosts.exists():
            log.write("system", "-", f"Cluster {cluster}", f"placement rule {rule.name} deleted: its side of a redundancy group is gone", True)
            rule.delete()
        elif now != rule.groups:
            type(rule).objects.filter(pk=rule.pk).update(groups=now)


def _whole(group):
    """Without a C that has no hosts."""
    return group if len(group["sides"]) < 3 or group["sides"][2]["hosts"] else {**group, "both": False, "sides": group["sides"][:2]}


def tidy():
    """Hosts that left a cluster leave its groups, and a group with an empty side is none any more: its hosts fail over to any host again."""
    names = {}
    with transaction.atomic():
        for cluster in Cluster.objects.select_for_update().exclude(redundancy=[]):
            # one that is in no other cluster stays: while a cluster or a site is renamed, its hosts follow a moment later
            listed = {pk for group in cluster.redundancy for side in group["sides"] for pk in side["hosts"]}
            here = {host.pk for host in Compute.objects.filter(pk__in=listed) if Cluster.of(host) in (cluster, None)}
            groups = [{**group, "sides": [{**side, "hosts": [pk for pk in side["hosts"] if pk in here]} for side in group["sides"]]} for group in cluster.redundancy]
            groups = [_whole(group) for group in groups if group["sides"][0]["hosts"] and group["sides"][1]["hosts"]]
            if groups != cluster.redundancy:
                _write(cluster, groups)
                log.write("system", "-", f"Cluster {cluster}", "redundancy groups: hosts that left the cluster taken out", True)
            names |= derive(groups)[0]
        for host in Compute.objects.filter(~Q(host_group="") | Q(pk__in=names)):
            if host.host_group != names.get(host.pk, ""):
                Compute.objects.filter(pk=host.pk).update(host_group=names.get(host.pk, ""))


def standing_by(cluster):
    """The hosts that VMs are kept off while the others do: C, and B where the VMs run on A."""
    return {pk for group in cluster.redundancy for side in group["sides"][1 if group["mode"] == STANDBY else 2:] for pk in side["hosts"]}


def recovery(cluster):
    """The hosts of the DR sites: no VM is balanced to them, moved there for planned work, or offered them when it is new, and they are never put to sleep."""
    return {pk for group in cluster.redundancy for side in group["sides"][2:] for pk in side["hosts"]}


def everywhere(hosts_of):
    """hosts_of(cluster), standing_by or recovery, for all clusters."""
    return {pk for cluster in Cluster.objects.exclude(redundancy=[]) for pk in hosts_of(cluster)}


def suggest(cluster, hosts):
    """Of the hosts for a new VM those that the groups want: none that stands by, and the side of a spread group with less memory in use."""
    waiting = standing_by(cluster)
    fine = [host for host in hosts if host.pk not in waiting]
    for group in cluster.redundancy:
        if group["mode"] != SPREAD:
            continue
        sides = [[host for host in fine if host.pk in side["hosts"]] for side in group["sides"][:2]]
        if all(sides):
            share = [sum(host.ram_usage or 0 for host in side) / len(side) for side in sides]
            fuller = sides[share.index(max(share))]
            fine = [host for host in fine if host not in fuller]
    return fine or hosts


def picture(cluster, members):
    """What the page draws: {groups: [...], loose: [hosts]}, each host with its memory (used, need, size in KiB; None when it does not answer) and VMs."""
    from instances.models import Instance

    from .views import read_hosts

    read_hosts(members)
    follow = set(focus.restarted(members).values_list("uuid", flat=True)) if members else set()
    vms = defaultdict(int)
    for pk in Instance.objects.filter(compute__in=members, is_template=False).values_list("compute", flat=True):
        vms[pk] += 1
    for host in members:
        found = spare.read([host])
        host.vms = vms[host.pk]
        host.known = found is not None
        if found:
            guests = found[1][host.pk]
            host.mem_size, host.mem_used, host.mem_need = found[0][host.pk], sum(guests.values()), sum(need for uuid, need in guests.items() if uuid in follow)
            host.mem_share = min(100, round(100 * host.mem_used / max(host.mem_size, 1)))
    by_pk, groups, waiting = {host.pk: host for host in members}, [], standing_by(cluster)
    for group in cluster.redundancy:
        sides = [[by_pk[pk] for pk in side["hosts"] if pk in by_pk] for side in group["sides"]]
        groups.append({**group, "sides": [*sides, []][:3], "third": len(sides) > 2, "away": sum(host.vms for hosts in sides for host in hosts if host.pk in waiting)})
    placed = {host.pk for group in groups for hosts in group["sides"] for host in hosts}
    return {"blank": {"name": _("Redundancy group"), "mode": STANDBY, "same": False, "sides": [[], [], []]}, "redundancy": groups,
            "loose": [host for host in members if host.pk not in placed]}


def _read(data, hosts):
    """([group, with was: its place among those before], what is wrong or None)"""
    groups = []
    for index in range(MOST):
        if f"name-{index}" not in data:
            continue
        mode = data.get(f"mode-{index}")
        group = _whole({"name": data[f"name-{index}"].strip()[:40], "mode": mode, "same": data.get(f"same-{index}") == "on", "both": data.get(f"both-{index}") == "on",
                        "was": data.get(f"was-{index}", ""), "sides": sides(data, hosts, f"{index}-")})
        if mode not in (STANDBY, SPREAD) or not group["name"] or group["name"] in {other["name"] for other in groups}:
            return groups, _("Give each redundancy group a name of its own.")
        if wrong := lone(group):
            return groups, wrong
        groups.append(group)
    return groups, None


def sides(data, hosts, before=""):
    return [{"hosts": [host.pk for host in hosts if data.get(f"at-{host.pk}") == before + side]} for side in "abc"]


def lone(group):
    if not (group["sides"][0]["hosts"] and group["sides"][1]["hosts"]):
        return _("Put at least one host in A and one in B of %(name)s.") % {"name": group["name"]}
    return None


def made(data, hosts):
    """(the group that the wizard for a new cluster asks for, or None; what is wrong with it or None)"""
    if data.get("redundancy") not in (STANDBY, SPREAD):
        return None, None
    group = _whole({"name": _("Redundancy group"), "mode": data["redundancy"], "same": False, "both": False, "sides": sides(data, hosts)})
    return group, lone(group)


@superuser_only
@require_POST
def save(request, pk):
    cluster = get_object_or_404(Cluster, pk=pk)
    back = redirect(same_origin_referer(request, reverse("computes")) + "#redundancy")
    hosts = focus.members(cluster)
    groups, wrong = _read(request.POST, hosts)
    if wrong:
        messages.error(request, wrong)
        return back
    renamed = {}
    for group in groups:
        was = group.pop("was")
        if was.isdecimal() and int(was[:3]) < len(cluster.redundancy):
            before = cluster.redundancy[int(was[:3])]
            renamed |= {label(before, side): label(group, side) for side in range(min(len(before["sides"]), len(group["sides"])))}
    names, failover = derive(groups)
    for host in hosts:
        host.host_group = names.get(host.pk, "")
    if cluster.goal == Cluster.ALL and groups != cluster.redundancy and (lacking := spare.lacking(hosts, failover=failover)):
        messages.error(request, _("The cluster is for high availability, and with these groups the VMs of these hosts would not all fit where they are to start: %(hosts)s") % {
            "hosts": ", ".join(host.name for host in lacking)})
        return back
    by_pk = {host.pk: host.name for host in hosts}
    told = "; ".join(f"{group['name']} ({group['mode']}): " + " | ".join(f"{called} {', '.join(by_pk[pk] for pk in side['hosts'])}" for called, side in zip(SIDES, group["sides"])) for group in groups)
    with audit(request, None, f"Cluster {cluster}", f"redundancy groups: {told or 'none'}"[:900]), transaction.atomic():
        for host in hosts:
            Compute.objects.filter(pk=host.pk).update(host_group=host.host_group)
        _write(cluster, groups, renamed)
        focus.ask_again(cluster)
    messages.success(request, _("Saved."))
    return back
