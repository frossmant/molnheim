"""Redundancy groups of a cluster (Cluster.redundancy): hosts that stand in for each other, and the VMs that are redundant on them. The same hosts may be in several,
each with other rules and other VMs, and on other sides. With POOL any host takes
over for any other. Else they are on sides, A, B and C: with STANDBY the VMs run on A, and only start on B when they must; with SPREAD they run on both. C is
not in every group: it is for disaster recovery, and takes what neither A nor B can. everyone: all VMs on its hosts that are in no other are in it, else those with
Instance.remote_restart, which know their group by its id. room: it is refused what would leave no room for them (computes.spare). What the rest of the panel goes by is written when a group
is saved: each host's sides as its host_groups, and where the VMs of a side start again, in that order, as Cluster.failover."""
import copy
from collections import defaultdict
from uuid import uuid4

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods, require_POST

from admin.decorators import superuser_only
from logs import audit as log
from logs.audit import audit

from . import bmc, focus, spare
from .failover import BEHAVIOUR, does, group_of, groups_of, hosts_in, key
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
    """({host: the labels of its sides, first that of a group with sides}, Cluster.failover)"""
    names, failover = defaultdict(list), {}
    for group in sorted(groups, key=lambda group: group["mode"] == POOL):
        labels = [label(group, side) for side in range(len(group["sides"]))]
        for side, called in enumerate(labels):
            for pk in group["sides"][side]["hosts"]:
                names[pk].append(called)
            failover[called] = [*([called] if group["same"] or group["mode"] == POOL else []), *(other for other in labels if other != called)]
    return names, failover


def lost_with(cluster, host):
    """(the hosts of its sides, those of A and B when a C can take over, whether it is to by itself), of all groups it is in"""
    together, sites, both = {host.pk}, set(), False
    for group in groups_of(cluster, host.pk):
        sides, both = [side["hosts"] for side in group["sides"]], both or bool(group.get("both"))
        if group["mode"] == POOL:
            continue
        together |= next(set(pks) for pks in sides if host.pk in pks)
        if len(sides) > 2 and host.pk not in sides[2]:
            sites |= {*sides[0], *sides[1]}
    return together, sites, both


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
    cluster.restart_rules.exclude(group="").exclude(group__in=[group["id"] for group in groups]).update(group="")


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
            if host.host_groups != (now := names.get(host.pk, [])) or host.host_group != (now[0] if now else ""):
                Compute.objects.filter(pk=host.pk).update(host_group=now[0] if now else "", host_groups=now)
        _remember()


def _remember():
    """A VM that was added to a group knows which: one from before is given that of its host, and one whose group is gone is in none."""
    from instances.models import Instance

    groups = {group["id"]: [pk for side in group["sides"] for pk in side["hosts"]] for cluster in Cluster.objects.exclude(redundancy=[]) for group in cluster.redundancy}
    chosen = Instance.objects.filter(remote_restart=True)
    chosen.exclude(redundancy_group="").exclude(redundancy_group__in=groups).update(remote_restart=None, redundancy_group="")
    for cluster in Cluster.objects.exclude(redundancy=[]):
        for pk in set().union(*map(hosts_in, cluster.redundancy)):
            chosen.filter(redundancy_group="", compute=pk).update(redundancy_group=group_of(cluster, pk)["id"])
    # those that are in one as all on its hosts are, or by a rule, are remembered too: moved away, they are missed
    others = Instance.objects.filter(remote_restart=None)
    others.exclude(redundancy_group="").exclude(redundancy_group__in=groups).update(redundancy_group="")
    for cluster in Cluster.objects.exclude(redundancy=[]):
        said = focus.answers(focus.members(cluster), cluster)
        for group in cluster.redundancy:
            there = others.filter(compute__in=groups[group["id"]], is_template=False)
            on = {pk for pk in there.values_list("pk", flat=True) if pk in said and said[pk].group == group["id"]}
            there.filter(pk__in=on).exclude(redundancy_group=group["id"]).update(redundancy_group=group["id"])
            there.exclude(pk__in=on).filter(redundancy_group=group["id"]).update(redundancy_group="")
            if not group.get("everyone"):  # only a rule would have it there
                ruled = cluster.restart_rules.filter(restart=True)
                from instances import chosen as chosen_vms

                there = chosen_vms.in_groups([pair for rule in ruled for pair in rule.vm_groups])
                others.filter(redundancy_group=group["id"]).exclude(tags__in=ruled.exclude(tag=None).values("tag")).exclude(pk__in=there).update(redundancy_group="")


def standing_by(cluster):
    """The hosts that VMs are kept off while the others do: C, and B where the VMs run on A; but not one on which those of another group run."""
    idle = {pk for group in cluster.redundancy for side in group["sides"][1 if group["mode"] == STANDBY else 2:] for pk in side["hosts"]}
    return idle - {pk for group in cluster.redundancy for side in group["sides"][:1 if group["mode"] == STANDBY else 2] for pk in side["hosts"]}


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
    """Gives each host its memory (mem_used, mem_size in KiB; known is False when it does not answer) and its VMs (guests: each with need, the KiB it
    takes, whether it is off, and group, the key of the one it is in)."""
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
            vm.off, vm.group = vm.uuid not in running, said[vm.pk].group if vm.pk in said else ""
            vm.need = running.get(vm.uuid) or (spare.memory(xml) if (xml := lost.latest_xml(vm)) else 0)
        host.vms, host.running, host.no_power = len(host.guests), running, bmc.trouble(host)
        if found:
            host.mem_size, host.mem_used = found[0][host.pk], sum(running.values())
            host.mem_share = min(100, round(100 * host.mem_used / max(host.mem_size, 1)))


def _found(hosts):
    """What spare.read gives, of hosts that are measured; None when one does not answer or is away."""
    if len(hosts) < 2 or not all(host.known and not host.maintenance for host in hosts):
        return None
    return {host.pk: host.mem_size for host in hosts}, {host.pk: dict(host.running) for host in hosts}


def _board(cluster, group, by_pk):
    """The group as redundancy_board.html draws it. Its hosts are copies, for they may be in others too: each with what the VMs of this group need (mem_need, and
    mem_held those that are off), how many these are (follow), and what the other groups keep there (mem_other)."""
    mine, sides = key(group), []
    keeping = [other for other in cluster.redundancy if other.get("room") and key(other) != mine]
    for host in by_pk.values():
        host.mem_other = 0
    for pks, keys in spare.teams(cluster) if keeping else ():
        hosts = [by_pk[pk] for pk in sorted(pks) if pk in by_pk]
        found = _found(hosts) if len(hosts) == len(pks) else None
        rules = spare.Rules(hosts, keys - {mine}) if found else None
        for host in hosts:
            host.mem_other = _keeps(host, found, rules) if rules else 0
    for side in group["sides"]:
        sides.append([])
        for host in (copy.copy(by_pk[pk]) for pk in side["hosts"] if pk in by_pk):
            sides[-1].append(host)
            if getattr(host, "guests", None) is None:  # the wizard's, not measured
                continue
            inside = [vm for vm in host.guests if vm.group == mine]
            host.follow, host.mem_need, host.mem_held = len(inside), sum(vm.need for vm in inside if not vm.off), sum(vm.need for vm in inside if vm.off)
    return {"room": False, "everyone": False, **group, "sides": [*sides, [], []][:3], "third": len(sides) > 2, "key": mine}


def _keeps(host, found, rules):
    """The KiB that are free on the host, and kept for the VMs of the rules' groups."""
    free = max(0, host.mem_size - rules.keep - host.mem_used)
    return max(0, free - spare.largest(found, rules, host.pk))


def _left(cluster, board, by_pk, waiting):
    """Gives the hosts of a group what is kept for its VMs (mem_kept, KiB, and kept_share of the host), and the group how many more it takes (more) of
    the size its VMs usually have (more_size, bytes). Neither when a host does not answer or is away."""
    hosts, mine = [host for side in board["sides"] for host in side], board["key"]
    pks, keys = next((team for team in spare.teams(cluster, {mine}) if mine in team[1]), (set(), set()))
    everywhere_ = [by_pk[pk] for pk in sorted(pks) if pk in by_pk]
    found = _found(everywhere_)
    if found is None:
        return {}
    if board["room"]:
        rules = spare.Rules(everywhere_, {mine})
        for host in hosts:
            host.mem_kept = _keeps(host, found, rules)
            host.kept_share = min(100 - host.mem_share, round(100 * host.mem_kept / max(host.mem_size, 1)))
    needs = sorted(vm.need for host in hosts for vm in host.guests if vm.group == mine and vm.need)
    size = needs[len(needs) // 2] if needs else 4 << 20
    run = [host.pk for host in hosts if host.pk not in waiting and not (board["mode"] == STANDBY and any(host.pk == other.pk for other in board["sides"][1]))]
    return {"more": spare.more(found, spare.Rules(everywhere_, keys), run, size, mine), "more_size": size << 10}


def _together(cluster, by_pk):
    """[host] of the hosts of groups that share some, for the bars above the groups: parts: [(the group's name, the KiB it keeps there, those its VMs would take there at
    most, when another host or side is lost)], and mem_free, what is left for any VM. Empty where no two groups share a host, or one does not answer."""
    if len([group for group in cluster.redundancy if any(hosts_in(group) & hosts_in(other) for other in cluster.redundancy if other is not group)]) < 2:
        return []
    shown = []
    for pk in sorted(set().union(*map(hosts_in, cluster.redundancy)), key=lambda pk: by_pk[pk].name if pk in by_pk else ""):
        if pk not in by_pk or not by_pk[pk].known:
            continue
        host, kept = copy.copy(by_pk[pk]), 0
        host.parts = []
        for pks, keys in spare.teams(cluster):
            hosts = [by_pk[other] for other in sorted(pks) if other in by_pk]
            if pk in pks and (found := _found(hosts)):
                kept = _keeps(host, found, spare.Rules(hosts))  # of all its groups at once
                host.parts += [(group["name"], alone) for group in groups_of(cluster, pk) if key(group) in keys and (alone := _keeps(host, found, spare.Rules(hosts, {key(group)})))]
        own = spare.own(cluster)
        host.mem_kept, host.mem_free = kept, max(0, host.mem_size - own - host.mem_used - kept)
        host.kept_share = min(100 - host.mem_share, round(100 * kept / max(host.mem_size, 1)))
        host.want = []
        for group in groups_of(cluster, pk):
            if not group.get("room") and (need := _comes(group, pk, by_pk)):
                host.want.append((group["name"], need, need > host.mem_free))
        shown.append(host)
    return shown


def _comes(group, pk, by_pk):
    """The KiB of the group's VMs that may start on the host, when what is lost at once is the most: another host of a group without sides, else the other side, shared by
    the hosts of its own. Those of the DR site only take what is lost with both."""
    needs = {other: sum(vm.need for vm in by_pk[other].guests if vm.group == key(group) and not vm.off) for other in hosts_in(group) if other in by_pk}
    if group["mode"] == POOL:
        return max((need for other, need in needs.items() if other != pk), default=0) // max(1, len(needs) - 1)
    sides = [side["hosts"] for side in group["sides"]]
    mine = next(number for number, hosts in enumerate(sides) if pk in hosts)
    lost = [other for number, hosts in enumerate(sides[:2]) if number != mine for other in hosts]
    return sum(needs.get(other, 0) for other in lost) // len(sides[mine])


def picture(cluster, members):
    """What the Availability page draws: {redundancy: its groups, loose: the hosts in none, loose_does: what is done with their VMs, outsiders: the VMs in no group
    on hosts that are in one, each with the groups it can join, together: _together}."""
    _measure(members)
    by_pk, groups, waiting = {host.pk: host for host in members}, [], standing_by(cluster)
    for group in cluster.redundancy:
        board, mine = _board(cluster, group, by_pk), key(group)
        hosts = [host for side in board["sides"] for host in side]
        rests = {host.pk for side in board["sides"][1 if group["mode"] == STANDBY else 2:] for host in side}
        # a host is off for all its groups once it is lost for one
        sooner = min((other for host in hosts for other in groups_of(cluster, host.pk)), key=lambda other: does(cluster, other).lost_after, default=group)
        groups.append({**board, "does": does(cluster, group), "sooner": (sooner["name"], does(cluster, sooner).lost_after) if does(cluster, sooner).lost_after < does(cluster, group).lost_after else None, "away": sum(host.follow if host.pk not in waiting else host.vms for host in hosts if host.pk in rests),
                       "vms": sum(host.vms for host in hosts), "follow": sum(host.follow for host in hosts),
                       "inside": [(host, inside) for host in hosts if (inside := [vm for vm in host.guests if vm.group == mine])], **_left(cluster, board, by_pk, waiting), "open": len(cluster.redundancy) == 1})
    taken, outsiders = set().union(*map(hosts_in, cluster.redundancy)), []
    said = focus.answers(members, cluster) if groups else {}
    for host in members:
        choices = [(key(group), group["name"]) for group in groups_of(cluster, host.pk)]
        for vm in host.guests:
            vm.choices = [choice for choice in choices if choice[0] != vm.group]
            vm.host, vm.rule = host, said[vm.pk].tag if vm.pk in said else ""
            if choices and not vm.group:
                outsiders.append(vm)
    return {"outsiders": outsiders, "together": _together(cluster, by_pk), "redundancy": groups, "loose": [host for host in members if host.pk not in taken], "loose_does": does(cluster, None)}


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


def _agrees(group, others, by_pk):
    """Raises ValidationError where the group and the others on its hosts contradict each other."""
    for other in others:
        shared = hosts_in(group) & hosts_in(other)
        names = ", ".join(sorted(by_pk[pk] for pk in shared if pk in by_pk))
        if shared and group["everyone"] and other.get("everyone"):
            raise ValidationError(_("The group %(group)s already has all VMs on %(hosts)s. Choose the VMs of one of the two groups.") % {"group": other["name"], "hosts": names})
        far, theirs = ({pk for side in one["sides"][2:] for pk in side["hosts"]} for one in (group, other))
        if wrong := (far ^ theirs) & shared:  # no VM runs there while its own host does
            raise ValidationError(_("%(hosts)s is at the DR site of one group and not of the other: with %(group)s it must be the same.") % {
                "group": other["name"], "hosts": ", ".join(sorted(by_pk[pk] for pk in wrong if pk in by_pk))})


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
    return _board(Cluster(), _sent(group, data, hosts) if "mode" in data else group, {host.pk: host for host in hosts})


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
        hosts = [host for host in focus.members(cluster) if group and host.pk in hosts_in(group)]
        mine = next((one["id"] for one in cluster.redundancy if group and one["name"] == group["name"]), "")
        if mine:  # those on a host that was taken out of it are in it no more
            Instance.objects.filter(redundancy_group=mine, compute__in=left).update(remote_restart=None, redundancy_group="")
        if vms is not None:
            there = Instance.objects.filter(compute__in=hosts, is_template=False)
            there.filter(redundancy_group=mine).exclude(pk__in=vms).update(remote_restart=None, redundancy_group="")
            there.filter(pk__in=vms).update(remote_restart=True, redundancy_group=mine)
        if group and group["room"]:
            focus.check(cluster, hosts)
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
    free, wrong, full, picked = focus.members(cluster), "", False, None
    group = {**blank(cluster), **(before or {"id": ""})}
    if not before and (first := next(iter(cluster.redundancy), None)):  # another one is mostly for the same hosts, with other rules
        group |= {name: first[name] for name in ("mode", "sides", "same", "both") if name in first}
    if before:
        group["behaviour"] = vars(does(cluster, before))
    else:
        group["name"] = next(name for name in (group["name"], *(f"{group['name']} {count}" for count in range(2, MOST + 2))) if name not in {one["name"] for one in cluster.redundancy})
    if request.method == "POST":
        others = [other for other in cluster.redundancy if other is not before]
        try:
            if "delete" in request.POST and before:
                _keep(request, cluster, others, f"delete redundancy group {was}")
                messages.success(request, _("The redundancy group is removed. Its VMs are no longer redundant."))
                return _back(cluster)
            had = group.get("behaviour") or {}
            group, picked = _sent(group, request.POST, free), {int(value) for value in request.POST.getlist("vm") if value.isdecimal() and len(value) < 19}
            new = _read(request.POST, free)
            group["behaviour"] = new["behaviour"]
            if new["name"] in {other["name"] for other in others}:
                raise ValidationError(_("Another redundancy group has this name."))
            by_pk = {host.pk: host.name for host in free}
            _agrees(new, others, by_pk)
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
            wrong, full = " ".join(error.messages), getattr(error, "code", "") == "room"
        else:
            messages.success(request, _("Saved."))
            return _back(cluster)
    _measure(free)
    for host in free:
        for vm in host.guests:
            vm.chosen = vm.pk in picked if picked is not None else bool(before) and vm.group == key(before)
            vm.elsewhere_in = next((other["name"] for other in cluster.redundancy if other is not before and key(other) == vm.group), "")
            vm.theirs = bool(vm.elsewhere_in) and vm.remote_restart is True  # chosen for that one: "all" leaves it there
    board = _board(cluster, group, {host.pk: host for host in free})
    placed = {host.pk for side in board["sides"] for host in side}
    return render(request, "computes/redundancy_edit.html", {
        "cluster": cluster, "board": board, "loose": [host for host in free if host.pk not in placed], "is_new": before is None, "wrong": wrong, "full": full, "only": bool(before) and request.GET.get("only") == "vms",
        "free": free, "crashes": Cluster.CRASHES, "hangs": Cluster.HANGS})


def take_out(request, cluster, vm):
    """Takes the VM out of its group, and gives that; None when it was in none. Of a group that has all VMs, or one that a rule puts it in, it is left out by its own word."""
    answer = focus.answers([vm.compute], cluster)[vm.pk]
    group = next((group for group in cluster.redundancy if key(group) == answer.group), None)
    if group:
        focus.set_restart(request, [vm], False if group.get("everyone") or answer.tag else None)
        if focus.answers([vm.compute], cluster)[vm.pk].group:  # a rule, or the group that has all others, would have it
            vm.refresh_from_db()
            focus.set_restart(request, [vm], False)
    return group


def _vm_of(cluster, pk):
    from instances.models import Instance

    return get_object_or_404(Instance.objects.select_related("compute"), pk=pk, compute__in=focus.members(cluster), is_template=False)


@superuser_only
@require_POST
def leave(request, pk, vm):
    """Takes one VM out of its group."""
    cluster = get_object_or_404(Cluster, pk=pk)
    vm = _vm_of(cluster, vm)
    if group := take_out(request, cluster, vm):
        messages.success(request, _("%(vm)s is no longer in %(group)s.") % {"vm": vm.name, "group": group["name"]})
    return _back(cluster)


@superuser_only
@require_POST
def join(request, pk, vm):
    """Puts one VM in the group that was chosen, out of the one it was in."""
    cluster = get_object_or_404(Cluster, pk=pk)
    vm, chosen = _vm_of(cluster, vm), request.POST.get("group", "")
    group = next((group for group in cluster.redundancy if chosen and key(group) == chosen), None)
    if group is None:
        messages.error(request, _("The redundancy group is no longer there."))
        return _back(cluster)
    try:
        focus.set_restart(request, [vm], True, group=chosen)
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
    else:
        messages.success(request, _("%(vm)s is in %(group)s now.") % {"vm": vm.name, "group": group["name"]})
    return _back(cluster)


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
