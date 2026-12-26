"""Redundancy groups of a cluster (Cluster.redundancy): hosts that stand in for each other, and the VMs that are redundant on them. With POOL any host takes
over for any other. Else they are on sides, A, B and C: with STANDBY the VMs run on A, and only start on B when they must; with SPREAD they run on both. C is
not in every group: it is for disaster recovery, and takes what neither A nor B can. everyone: all VMs on its hosts are redundant, else those with
Instance.remote_restart, which know their group by its id. room: it is refused what would leave no room for them (computes.spare). What the rest of the panel goes by is written when a group
is saved: each host's side as its host_group, and where the VMs of a side start again, in that order, as Cluster.failover."""
from collections import defaultdict
from uuid import uuid4

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods

from admin.decorators import superuser_only
from logs import audit as log
from logs.audit import audit

from . import bmc, focus, spare
from .failover import BEHAVIOUR, behaviour
from .models import Cluster, Compute

POOL, STANDBY, SPREAD = "pool", "standby", "spread"
SIDES = ("A", "B", "C (DR site)")  # C, the disaster recovery site, only takes VMs of lost hosts and crashed ones
MOST = 20  # groups of a cluster


def label(group, side):
    """What a side is called where hosts are named: rules, Health."""
    if group["mode"] == POOL:
        return group["name"]
    return f"{group['name']}: {SIDES[side]}"


def derive(groups):
    """({host: its side's label}, Cluster.failover)"""
    names, failover = {}, {}
    for group in groups:
        labels = [label(group, side) for side in range(len(group["sides"]))]
        for side, called in enumerate(labels):
            names |= dict.fromkeys(group["sides"][side]["hosts"], called)
            failover[called] = [*([called] if group["same"] or group["mode"] == POOL else []), *(other for other in labels if other != called)]
    return names, failover


def lost_with(cluster, host):
    """(the hosts of its side, those of A and B when a C can take over, whether it is to by itself)"""
    for group in cluster.redundancy:
        sides = [side["hosts"] for side in group["sides"]]
        for pks in sides:
            if host.pk in pks and group["mode"] != POOL:
                return set(pks), {*sides[0], *sides[1]} if len(sides) > 2 and pks is not sides[2] else set(), bool(group.get("both"))
    return {host.pk}, set(), False


def _write(cluster, groups, renamed=None):
    """Keeps the groups, and the rules that name their sides in step. A rule that named nothing else goes: an "only" without a host would allow none."""
    groups = [group if group.get("id") else {**group, "id": uuid4().hex[:12]} for group in groups]  # what its VMs remember, whatever its name
    _names, failover = derive(groups)
    Cluster.objects.filter(pk=cluster.pk).update(redundancy=groups, failover=failover)
    for rule in cluster.apart_rules.all():
        now = [name for name in ((renamed or {}).get(name, name) for name in rule.groups) if name in failover]
        if rule.groups and not now and not rule.hosts.exists():
            log.write("system", "-", f"Cluster {cluster}", f"placement rule {rule.name} deleted: its side of a redundancy group is gone", True)
            rule.delete()
        elif now != rule.groups:
            type(rule).objects.filter(pk=rule.pk).update(groups=now)


def _stands(group):
    """Whether it has hosts that can take over for others."""
    sides = [side["hosts"] for side in group["sides"]]
    return len(sides[0]) > 1 if group["mode"] == POOL else bool(sides[0] and sides[1])


def _whole(group):
    """Without the sides it does not use: a C that has no hosts, and all but the first of a pool."""
    if group["mode"] == POOL:
        return {**group, "same": False, "both": False, "sides": group["sides"][:1]}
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
            groups = [_whole(group) for group in groups if _stands(group)]
            if groups != cluster.redundancy or any(not group.get("id") for group in groups):
                _write(cluster, groups)
            if groups != cluster.redundancy:
                log.write("system", "-", f"Cluster {cluster}", "redundancy groups: hosts that left the cluster taken out", True)
            names |= derive(groups)[0]
        for host in Compute.objects.filter(~Q(host_group="") | Q(pk__in=names)):
            if host.host_group != names.get(host.pk, ""):
                Compute.objects.filter(pk=host.pk).update(host_group=names.get(host.pk, ""))
        _remember()


def _remember():
    """A VM that was added to a group knows which: one from before is given that of its host, and one whose group is gone is in none."""
    from instances.models import Instance

    groups = {group["id"]: [pk for side in group["sides"] for pk in side["hosts"]] for cluster in Cluster.objects.exclude(redundancy=[]) for group in cluster.redundancy}
    chosen = Instance.objects.filter(remote_restart=True)
    chosen.exclude(redundancy_group="").exclude(redundancy_group__in=groups).update(remote_restart=None, redundancy_group="")
    for key, hosts in groups.items():
        chosen.filter(redundancy_group="", compute__in=hosts).update(redundancy_group=key)
    # those that are in one as all on its hosts are, or by a rule, are remembered too: moved away, they are missed
    others = Instance.objects.filter(remote_restart=None)
    others.exclude(redundancy_group="").exclude(redundancy_group__in=groups).update(redundancy_group="")
    for cluster in Cluster.objects.exclude(redundancy=[]):
        said = focus.answers(focus.members(cluster), cluster)
        for group in cluster.redundancy:
            there = others.filter(compute__in=groups[group["id"]], is_template=False)
            on = {pk for pk in there.values_list("pk", flat=True) if pk in said and said[pk].on}
            there.filter(pk__in=on).exclude(redundancy_group=group["id"]).update(redundancy_group=group["id"])
            there.exclude(pk__in=on).filter(redundancy_group=group["id"]).update(redundancy_group="")
            if not group.get("everyone"):  # only a rule would have it there
                ruled = cluster.restart_rules.filter(restart=True)
                from instances import chosen as chosen_vms

                there = chosen_vms.in_groups([pair for rule in ruled for pair in rule.vm_groups])
                others.filter(redundancy_group=group["id"]).exclude(tags__in=ruled.exclude(tag=None).values("tag")).exclude(pk__in=there).update(redundancy_group="")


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


def _measure(members):
    """Gives each host its memory (mem_used, mem_size in KiB; known is False when it does not answer), its VMs (guests: each with need, the KiB it
    takes, whether it is off, and redundant), how many of them are redundant (follow), and what these take: mem_need, and mem_held those that are off."""
    from instances.models import Instance

    from . import lost
    from .views import read_hosts

    read_hosts(members)
    said, there = focus.answers(members), defaultdict(list)
    for vm in Instance.objects.filter(compute__in=members, is_template=False).only("pk", "name", "uuid", "compute", "remote_restart", "redundancy_group").order_by("name"):
        there[vm.compute_id].append(vm)
    for host in members:
        found, host.guests = spare.running([host]), there[host.pk]
        host.known, running = found is not None, found[1][host.pk] if found else {}
        for vm in host.guests:
            vm.off, vm.redundant = vm.uuid not in running, vm.pk in said and said[vm.pk].on
            vm.need = running.get(vm.uuid) or (spare.memory(xml) if (xml := lost.latest_xml(vm)) else 0)
        host.vms, host.follow, host.mem_need = len(host.guests), sum(vm.redundant for vm in host.guests), sum(vm.need for vm in host.guests if vm.redundant and not vm.off)
        host.mem_held = sum(vm.need for vm in host.guests if vm.redundant and vm.off)
        host.running, host.no_power = running, bmc.trouble(host)
        if found:
            host.mem_size, host.mem_used = found[0][host.pk], sum(running.values())
            host.mem_share = min(100, round(100 * host.mem_used / max(host.mem_size, 1)))


def _board(group, by_pk):
    """The group as redundancy_board.html draws it."""
    sides = [[by_pk[pk] for pk in side["hosts"] if pk in by_pk] for side in group["sides"]]
    return {"room": False, "everyone": False, **group, "sides": [*sides, [], []][:3], "third": len(sides) > 2}


def _left(board, waiting):
    """Gives the hosts of a group what is kept for its VMs (mem_kept, KiB, and kept_share of the host), and the group how many more it takes (more) of
    the size its VMs usually have (more_size, bytes). Neither when a host does not answer or is away."""
    hosts = [host for side in board["sides"] for host in side]
    if len(hosts) < 2 or not all(host.known and not host.maintenance for host in hosts):
        return {}
    found = {host.pk: host.mem_size for host in hosts}, {host.pk: dict(host.running) for host in hosts}
    rules = spare.Rules(hosts)
    if board["room"]:
        for host in hosts:
            free = max(0, host.mem_size - rules.keep - host.mem_used)
            host.mem_kept = max(0, free - spare.largest(found, rules, host.pk, False))
            host.kept_share = min(100 - host.mem_share, round(100 * host.mem_kept / max(host.mem_size, 1)))
    needs = sorted(vm.need for host in hosts for vm in host.guests if vm.redundant and vm.need)
    size = needs[len(needs) // 2] if needs else 4 << 20
    return {"more": spare.more(found, rules, [host.pk for host in hosts if host.pk not in waiting], size), "more_size": size << 10}


def _taken(cluster, but=None):
    return {pk for group in cluster.redundancy if group["name"] != but for side in group["sides"] for pk in side["hosts"]}


def picture(cluster, members):
    """What the Availability page draws: {redundancy: its groups, loose: the hosts in none, loose_does: what is done with their VMs}."""
    _measure(members)
    by_pk, groups, waiting = {host.pk: host for host in members}, [], standing_by(cluster)
    for group in cluster.redundancy:
        board = _board(group, by_pk)
        hosts = [host for side in board["sides"] for host in side]
        groups.append({**board, "does": behaviour(cluster, hosts[0].pk if hosts else 0), "away": sum(host.vms for host in hosts if host.pk in waiting),
                       "vms": sum(host.vms for host in hosts), "follow": sum(host.follow for host in hosts),
                       "inside": [(host, inside) for host in hosts if (inside := [vm for vm in host.guests if vm.redundant])], **_left(board, waiting)})
    taken = _taken(cluster)
    return {"redundancy": groups, "loose": [host for host in members if host.pk not in taken], "loose_does": behaviour(cluster, 0)}


def _read(data, hosts):
    """The group that a form sent, for these hosts; raises ValidationError."""
    group = _whole({"name": data.get("group_name", "").strip()[:40], "mode": data.get("mode"), "sides": sides(data, hosts),
                    **{name: data.get(name) == "on" for name in ("same", "both", "room")}, "everyone": data.get("vms") == "all", "behaviour": focus.options(data)})
    if group["mode"] not in (POOL, STANDBY, SPREAD):
        raise ValidationError(_("Choose which hosts take over for others."))
    if not group["name"]:
        raise ValidationError(_("Give the redundancy group a name."))
    if not _stands(group):
        raise ValidationError(_("Put at least two hosts in the group.") if group["mode"] == POOL else _("Put at least one host in A and one in B."))
    return group


def sides(data, hosts):
    return [{"hosts": [host.pk for host in hosts if data.get(f"at-{host.pk}") == side]} for side in "abc"]


def blank(cluster):
    """A group before anything is chosen."""
    return {"name": _("Main group"), "mode": SPREAD, "same": False, "both": False, "everyone": False, "room": True, "sides": [{"hosts": []}, {"hosts": []}],
            "behaviour": {name: getattr(cluster, name) for name in BEHAVIOUR}}


def made(data, hosts):
    """The group that the wizard for a new cluster asks for, or None; raises ValidationError."""
    return _read(data, hosts) if data.get("mode") else None


def _sent(group, data, hosts):
    """The group as a form that was refused has it."""
    return _whole({**group, "name": data.get("group_name", "")[:40], "mode": data.get("mode", ""), "sides": sides(data, hosts), "everyone": data.get("vms") == "all",
                   **{name: data.get(name) == "on" for name in ("same", "both", "room")}})


def asked(data, hosts):
    """The wizard's board; hosts: those it offers, whose memory is not read."""
    group = {**blank(Cluster()), "mode": ""}
    return _board(_sent(group, data, hosts) if "mode" in data else group, {host.pk: host for host in hosts})


def _back(cluster):
    from .availability import at

    return at(cluster)


def _keep(request, cluster, groups, said, group=None, renamed=None, vms=None, left=()):
    """Saves the groups of the cluster. group: the one that is new or changed; vms: the keys of its VMs when not all are in it; left: the hosts taken out of it. Raises ValidationError, and
    changes nothing, when it is to keep room and cannot."""
    from instances.models import Instance

    with transaction.atomic():
        _write(cluster, groups, renamed)
        tidy()
        cluster = Cluster.objects.get(pk=cluster.pk)
        hosts = [host for host in focus.members(cluster) if group and any(host.pk in side["hosts"] for side in group["sides"])]
        key = next((one["id"] for one in cluster.redundancy if group and one["name"] == group["name"]), "")
        if key:  # those on a host that was taken out of it are in it no more
            Instance.objects.filter(redundancy_group=key, compute__in=left).update(remote_restart=None, redundancy_group="")
        if vms is not None:
            there = Instance.objects.filter(compute__in=hosts, is_template=False)
            there.filter(redundancy_group=key).exclude(pk__in=vms).update(remote_restart=None, redundancy_group="")
            there.filter(pk__in=vms).update(remote_restart=True, redundancy_group=key)
        if group and group["room"]:
            focus.check(hosts)
        focus.ask_again(cluster)
        with audit(request, None, f"Cluster {cluster}", said[:900]):
            pass


def begin(request, cluster, group):
    """The first group of a new cluster."""
    _keep(request, cluster, [group], f"redundancy group {group['name']} ({group['mode']})", group)


@superuser_only
@require_http_methods(["GET", "POST"])
def edit(request, pk):
    """The page of one group, a new one or the one that ?group= names, at the side of the Availability page."""
    cluster = get_object_or_404(Cluster, pk=pk)
    was = request.GET.get("group", "")
    before = next((group for group in cluster.redundancy if group["name"] == was), None)
    if was and before is None or before is None and len(cluster.redundancy) >= MOST:
        messages.error(request, _("The redundancy group is no longer there.") if was else _("The cluster has as many redundancy groups as it can."))
        return _back(cluster)
    hosts, taken, wrong, picked = focus.members(cluster), _taken(cluster, was), "", None
    free = [host for host in hosts if host.pk not in taken]
    group = {**blank(cluster), **(before or {})}
    if before:
        group["behaviour"] = {name: getattr(behaviour(cluster, before["sides"][0]["hosts"][0]), name) for name in BEHAVIOUR}
    else:
        group["name"] = next(name for name in (group["name"], *(f"{group['name']} {count}" for count in range(2, MOST + 2))) if name not in {one["name"] for one in cluster.redundancy})
    if request.method == "POST":
        others = [other for other in cluster.redundancy if other is not before]
        try:
            if "delete" in request.POST and before:
                _keep(request, cluster, others, f"delete redundancy group {was}")
                messages.success(request, _("The redundancy group is removed. The VMs on its hosts are no longer redundant."))
                return _back(cluster)
            had = group.get("behaviour") or {}
            group, picked = _sent(group, request.POST, free), {int(value) for value in request.POST.getlist("vm") if value.isdecimal() and len(value) < 19}
            new = _read(request.POST, free)
            group["behaviour"] = new["behaviour"]
            if new["name"] in {other["name"] for other in others}:
                raise ValidationError(_("Another redundancy group has this name."))
            by_pk = {host.pk: host.name for host in hosts}
            said = f'redundancy group "{new["name"]}": ' + " | ".join(
                f"{called} {', '.join(by_pk[key] for key in side['hosts'])}" for called, side in zip(SIDES, new["sides"]))
            said += "".join(f", {name.replace('_', ' ')}: {({True: 'yes', False: 'no'}[value] if isinstance(value, bool) else value)}" for name, value in [
                ("mode", new["mode"]), ("VMs", "all" if new["everyone"] else len(picked)), ("keep room", bool(new["room"])),
                *((name, value) for name, value in new["behaviour"].items() if had.get(name) != value)])
            renamed = {label(before, side): label(new, side) for side in range(min(len(before["sides"]), len(new["sides"])))} if before else None
            if before:
                new["id"] = before.get("id", "")
            was_there = {pk for side in before["sides"] for pk in side["hosts"]} if before else set()
            _keep(request, cluster, [new if other is before else other for other in cluster.redundancy] if before else [*others, new], said, new, renamed,
                  None if new["everyone"] else picked, was_there - {pk for side in new["sides"] for pk in side["hosts"]})
        except ValidationError as error:
            wrong = " ".join(error.messages)
        else:
            messages.success(request, _("Saved."))
            return _back(cluster)
    _measure(free)
    for host in free:
        for vm in host.guests:
            vm.chosen = vm.pk in picked if picked is not None else vm.redundant or vm.remote_restart is True and vm.redundancy_group in ("", group.get("id", ""))
    board = _board(group, {host.pk: host for host in free})
    placed = {host.pk for side in board["sides"] for host in side}
    return render(request, "computes/redundancy_edit.html", {
        "cluster": cluster, "board": board, "loose": [host for host in free if host.pk not in placed], "is_new": before is None, "wrong": wrong, "elsewhere": len(hosts) - len(free),
        "free": free, "crashes": Cluster.CRASHES, "hangs": Cluster.HANGS})


@superuser_only
@require_http_methods(["GET", "POST"])
def others(request, pk):
    """What is done with the VMs of the hosts that are in no group."""
    cluster, wrong = get_object_or_404(Cluster, pk=pk), ""
    if request.method == "POST":
        try:
            values = focus.options({"on_hang": request.POST.get("on_hang", "")}) | {"crash_others": request.POST.get("crash_others") == "on"}
        except ValidationError as error:
            wrong = " ".join(error.messages)
        else:
            changed = {name: value for name, value in values.items() if value != getattr(cluster, name)}
            if changed:
                with audit(request, None, f"Cluster {cluster}", ", ".join(focus.told(name, value) for name, value in changed.items())):
                    Cluster.objects.filter(pk=cluster.pk).update(**changed)
            messages.success(request, _("Saved."))
            return _back(cluster)
    return render(request, "computes/redundancy_others.html", {
        "cluster": cluster, "of": request.POST if wrong else cluster, "wrong": wrong, "hangs": Cluster.HANGS})
