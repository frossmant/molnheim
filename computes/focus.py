"""Which VMs are redundant: started on another host when they crash or their host is lost (computes.rescue). A redundancy group says so for the VMs on its
hosts (computes.redundancy): for all, or for those added to it. A host may be in several groups, each with rules of its own: a VM is in one of them, or in none. A crash stops the VMs of the host: they are started again, not kept running. A group
that keeps room (computes.spare) wants an equal for every host, another of the group with as many CPUs and as much memory."""
from typing import NamedTuple

from django.core.exceptions import ValidationError
from django.db.models import Max
from django.utils.translation import gettext as _

from accounts.rights import in_vm_group
from logs.audit import audit_vm

from . import spare
from .failover import behaviour, does, everyone, group_of, groups_of, hosts_in, key
from .models import Cluster, Compute

SPREAD = 0.02  # of the memory, that two equal hosts may differ by


def options(data):
    """{field: value} of what a form sent of when a host is lost and what is done with a VM that crashes; raises ValidationError."""
    found = {}
    if "on_crash" in data:
        if data["on_crash"] not in dict(Cluster.CRASHES):
            raise ValidationError(_("Choose what is done when a VM crashes."))
        found["on_crash"] = data["on_crash"]
    if "lost_after" in data:
        if not data["lost_after"].isdecimal() or not 3 <= int(data["lost_after"][:9]) <= 240:
            raise ValidationError(_("A host is lost after 3 to 240 minutes."))
        found["lost_after"] = int(data["lost_after"])
        # a form that has the number has these too, and a switch that is off is not sent
        found.update({name: data.get(name) == "on" for name in ("crash_others", "failback")})
    if "on_hang" in data:
        if data["on_hang"] not in dict(Cluster.HANGS):
            raise ValidationError(_("Choose what is done with a frozen VM."))
        found["on_hang"] = data["on_hang"]
    return found


def measured(hosts):
    """{host: (its memory in bytes, its CPUs)} as the monitor read them last."""
    from instances.models import HostSample

    newest = HostSample.objects.filter(compute__in=hosts, ram__gt=0, cores__gt=0).values("compute").order_by().annotate(last=Max("pk")).values("last")
    return {pk: (ram, cores) for pk, ram, cores in HostSample.objects.filter(pk__in=newest).values_list("compute", "ram", "cores")}


def sizes(hosts):
    """As measured; a host the monitor did not read yet, as a new one, is asked now."""
    from .views import read_hosts

    found = measured(hosts)
    fresh = [host for host in hosts if host.pk not in found]
    if fresh:
        read_hosts(fresh)
        found |= {host.pk: (host.shown_capacity["memory"], host.shown_capacity["cpus"]) for host in fresh if host.status is True and host.shown_capacity}
    return found


def equal(one, other):
    """Of two sizes. Firmware takes its part of the memory: the same modules show some MiB more or less."""
    return one[1] == other[1] and abs(one[0] - other[0]) <= max(one[0], other[0]) * SPREAD


def alone(hosts, found):
    """Those of the hosts, of which the size is known, that no other equals."""
    return [host for host in hosts if host.pk in found and not any(
        other.pk != host.pk and other.pk in found and equal(found[host.pk], found[other.pk]) for other in hosts)]


def check(cluster, hosts):
    """Refuses the hosts of a redundancy group that is to keep room, when it cannot, with what the other groups on these hosts keep."""
    found = sizes(hosts)
    if unknown := [host.name for host in hosts if host.pk not in found]:
        raise ValidationError(_("The memory and CPUs of these hosts are not known, so the room cannot be checked: %(hosts)s") % {"hosts": ", ".join(unknown)})
    if single := alone(hosts, found):
        raise ValidationError(_("To keep room, each host needs another in the group with the same memory and CPUs. These have none: %(hosts)s") % {
            "hosts": ", ".join(f"{host.name} ({size(found[host.pk])})" for host in single)})
    lacking = spare.lacking(next(team for team in spare.rooms(cluster, members(cluster)) if hosts[0] in team))
    if lacking is None:
        raise ValidationError(_("To keep room, all hosts of the group must answer, so that it can be checked."))
    if lacking:
        raise ValidationError(_("There is no room for the VMs of these hosts on the others if one is lost: %(hosts)s. Add fewer VMs to the group, or choose “As far as there is room”.") % {
            "hosts": ", ".join(host.name for host in lacking)}, code="room")


def size(measure):
    return _("%(memory)s GiB, %(cpus)s CPUs") % {"memory": round(measure[0] / 2**30), "cpus": measure[1]}


def members(cluster):
    return [host for host in Compute.objects.filter(cluster=cluster.name).order_by("name") if cluster.contains(host)]


def unequal():
    """[{host, size}] for the Health page: hosts of a group that keeps room which no other of it equals, as when one was changed."""
    rows = []
    for cluster in Cluster.objects.exclude(redundancy=[]):
        fleet, single = members(cluster), {}
        for group in cluster.redundancy if any(group.get("room") for group in cluster.redundancy) else ():
            hosts = [host for host in fleet if group.get("room") and host.pk in hosts_in(group)]
            found = measured(hosts)
            if len(found) == len(hosts):  # one not read yet may be the equal
                single |= {host.pk: {"host": host, "size": size(found[host.pk])} for host in alone(hosts, found)}
        rows += single.values()
    return rows


def ask_again(cluster):
    """What was found of its hosts was of other VMs: they are asked again at the worker's next pass."""
    Compute.objects.filter(pk__in=[host.pk for host in members(cluster)]).update(loss={}, loss_accepted="")
    from instances.models import Instance

    Instance.objects.filter(compute__in=members(cluster)).exclude(elsewhere={}).update(elsewhere={})


SAID = {"on_crash": "after a crash", "crash_others": "start other crashed VMs on their host", "on_hang": "a frozen VM", "failback": "move VMs back to a lost host"}


def told(name, value):
    """A field of options as the audit log has it."""
    return f"lost after {value} minutes" if name == "lost_after" else f"{SAID[name]}: {value if isinstance(value, str) else 'on' if value else 'off'}"


def beside(host):
    """The other hosts of its redundancy groups."""
    cluster = Cluster.of(host)
    pks = set().union(*map(hosts_in, groups_of(cluster, host.pk))) - {host.pk}
    return [other for other in members(cluster) if other.pk in pks] if pks else []


def keeps_room(hosts):
    """Whether these hosts, all of one cluster, are in groups that keep room."""
    cluster = Cluster.of(hosts[0])
    return bool(cluster) and all(any(group.get("room") for group in groups_of(cluster, host.pk)) for host in hosts)


class Answer(NamedTuple):
    on: bool  # redundant: started on another host when its own is lost, and when it crashes as crash says
    stays: bool
    crash: str  # Cluster.CRASHES; empty: it is left off
    tag: str = ""  # or VM group, of the rule that says whether it is on
    outside: bool = False  # it was added to a redundancy group that its host is not in
    group: str = ""  # the key of the redundancy group it is in, when it is on
    hang: str = ""  # Cluster.HANGS: what is done when it is frozen


def answers(hosts, cluster=None):
    """{VM: Answer} for the VMs of these hosts, all of one cluster: what the VM itself says, else the first rule for one of its tags or its VM group, else the redundancy group
    of its host that has all VMs. On a host in no group none is redundant."""
    from instances.models import Instance

    cluster = cluster or (Cluster.of(hosts[0]) if hosts else None)
    if cluster is None:
        return {}
    rules, found, on_host = list(cluster.restart_rules.select_related("tag")), {}, {host.pk: groups_of(cluster, host.pk) for host in hosts}
    others = {host.pk: behaviour(cluster, host.pk) for host in hosts}
    tags = {}
    if rules:
        for vm, tag in Instance.tags.through.objects.filter(instance__compute__in=hosts, tag__in=[rule.tag_id for rule in rules]).values_list("instance", "tag"):
            tags.setdefault(vm, set()).add(tag)
    for pk, host, own, crash, home, pinned, place in Instance.objects.filter(compute__in=hosts, is_template=False).values_list(
            "pk", "compute", "remote_restart", "on_crash", "redundancy_group", "pinned", "vm_group"):
        groups = {key(group): group for group in on_host.get(host, ())}
        outside = own is not False and bool(home) and home not in groups
        if outside:
            own = None  # here it is as any other
        mine = [rule for rule in rules if rule.tag_id in tags.get(pk, ()) or any(one == cluster.pk and in_vm_group(place, path) for one, path in rule.vm_groups)]
        said = next((rule for rule in mine if rule.restart is not None), None) if own is None else None
        wanted = own if own is not None else said.restart if said else None
        if wanted is None:
            group = everyone(groups.values())
        elif not wanted:
            group = None
        else:
            group = groups.get(home if own else said.group) or group_of(cluster, host)
        on, stays = group is not None, pinned or any(rule.pinned for rule in mine)
        acts = does(cluster, group) if on else others[host]
        crash = crash or next((rule.on_crash for rule in mine if rule.on_crash), "")
        said_so = bool(crash)
        crash = crash or acts.on_crash
        if not on:  # it is not to go anywhere
            crash = Cluster.HERE if said_so or acts.crash_others else ""
        found[pk] = Answer(on, stays, crash, said.name if said else "", outside, key(group) if on else "", acts.on_hang)
    return found


def _of(hosts, test):
    from instances.models import Instance

    return Instance.objects.filter(pk__in=[pk for pk, answer in answers(hosts).items() if test(answer)]).order_by("name")


def restarted(hosts):
    """The VMs of these hosts, all of one cluster, that are started on another host when their host is lost."""
    return _of(hosts, lambda answer: answer.on)


def roomy(hosts):
    """The keys of the redundant VMs of these hosts, all of one cluster, whose group keeps room: when a host is lost, theirs is not for others."""
    cluster = Cluster.of(hosts[0]) if hosts else None
    groups = {key(group) for group in cluster.redundancy if group.get("room")} if cluster else set()
    return {pk for pk, answer in answers(hosts, cluster).items() if answer.group in groups} if groups else set()


def crashing(cluster, hosts):
    """[(VM, Cluster.CRASHES)]: the VMs of the cluster that are started again when they crash, and how."""
    from instances.models import Instance

    found = {pk: answer.crash for pk, answer in answers(hosts, cluster).items() if answer.crash}
    return [(vm, found[vm.pk]) for vm in Instance.objects.filter(pk__in=found).order_by("name")]


def staying(hosts):
    """Those that the panel moves to no other host."""
    return _of(hosts, lambda answer: answer.stays)


CHOICES = {"policy": None, "on": True, "off": False}  # what a VM's form sends
AUDITED = {None: "as its redundancy group", True: "on", False: "off"}


def named(key):
    """(cluster, group) of the redundancy group with that id, or (None, None)."""
    return next(((cluster, group) for cluster in Cluster.objects.exclude(redundancy=[]) for group in cluster.redundancy if key and group.get("id") == key), (None, None))


def outside():
    """The VMs of a redundancy group, added or with all others on its hosts, that are on a host that is not in it (home: its name), as after a move by hand.
    One that is redundant where it is now, in a group of all, is at home there."""
    from instances.models import Instance

    groups = {group["id"]: (group["name"], {pk for side in group["sides"] for pk in side["hosts"]})
              for cluster in Cluster.objects.exclude(redundancy=[]) for group in cluster.redundancy if group.get("id")}
    rows, open_ = [], {pk for cluster in Cluster.objects.exclude(redundancy=[]) for group in cluster.redundancy if group.get("everyone") for side in group["sides"] for pk in side["hosts"]}
    for vm in Instance.objects.exclude(remote_restart=False).filter(is_template=False, redundancy_group__in=groups).select_related("compute").order_by("name"):
        vm.home, hosts = groups[vm.redundancy_group]
        if vm.compute_id not in hosts and (vm.remote_restart or vm.compute_id not in open_):
            rows.append(vm)
    return rows


def homes():
    """{VM: the hosts of its redundancy group}, of those that are redundant or were added to a group: a plan that moves VMs keeps them there, or brings
    them back."""
    found, elsewhere = {}, {vm.pk: vm.redundancy_group for vm in outside()}
    for cluster in Cluster.objects.exclude(redundancy=[]):
        hosts = members(cluster)
        said = answers(hosts, cluster)
        for group in cluster.redundancy:
            pks = hosts_in(group)
            inside = [pk for pk, answer in said.items() if answer.group == key(group) and pk not in elsewhere]
            found |= dict.fromkeys(inside, pks) | {pk: pks for pk, home in elsewhere.items() if home == group.get("id")}
    return found


def rests():
    """{VM: the hosts of its redundancy group that stand by for it}: it runs on the others while these do. Such a host may run the VMs of another group."""
    found = {}
    for cluster in Cluster.objects.exclude(redundancy=[]):
        idle = {key(group): {pk for side in group["sides"][1 if group["mode"] == "standby" else 2:] for pk in side["hosts"]} for group in cluster.redundancy}
        if any(idle.values()):
            found |= {pk: idle[answer.group] for pk, answer in answers(members(cluster), cluster).items() if answer.group and idle[answer.group]}
    return found


def own_answers(data, vm):
    """{field: value} of the host a form chose for the VM alone and what is done when it crashes; raises ValidationError."""
    from .apart import forbidden

    found = {}
    if "on_crash" in data:
        if data["on_crash"] not in ("", *dict(Cluster.CRASHES)):
            raise ValidationError(_("Choose what is done when a VM crashes."))
        found["on_crash"] = data["on_crash"]
    if "can_pin" in data:  # a switch that is off is not sent
        found["pinned"] = data.get("pinned") == "on"
    if "failover_host" in data:
        host = next((host for host in [vm.compute, *beside(vm.compute)] if str(host.pk) == data["failover_host"]), None)
        if data["failover_host"] and host is None:
            raise ValidationError(_("Choose a host of the cluster."))
        if host and (rule := forbidden(vm.pk, host)):
            raise ValidationError(_("The rule %(rule)s does not let the VM run on %(host)s") % {"rule": rule.name, "host": host.name})
        found["failover_host_id"] = host.pk if host else None
    return found


def picked(cluster, host, choice):
    """The key of the redundancy group on the host that a form chose for a VM, or None: "yes", or True, is that of its host, else a group's own key."""
    groups = groups_of(cluster, host)
    if choice in ("yes", True):
        return key(group_of(cluster, host)) if groups else None
    return next((choice for group in groups if key(group) == choice), None) if choice else None


def start_as(vm, choice):
    """A new VM is in a redundancy group of its host, "yes" or the key of one, or in none, "no"; without a choice it is as the group does that has all."""
    cluster = Cluster.of(vm.compute)
    groups, home = groups_of(cluster, vm.compute_id), picked(cluster, vm.compute_id, choice)
    if choice == "no" and groups:
        wanted, home = False if everyone(groups) else None, ""
    elif home:
        wanted = None if everyone(groups) and key(everyone(groups)) == home else True
        home = home if wanted else ""
    else:
        return
    if vm.remote_restart is not wanted or vm.redundancy_group != home:
        type(vm).objects.filter(pk=vm.pk).update(remote_restart=wanted, redundancy_group=home)
        vm.remote_restart, vm.redundancy_group = wanted, home


def chosen(value):
    """(whether the VM is redundant, a value of CHOICES; the key of the group, or empty) of what a form sent: a key of CHOICES, or "in-" and a group's; None when neither."""
    if value and value.startswith("in-") and named(value[3:])[1]:
        return True, value[3:]
    return (CHOICES[value], "") if value in CHOICES else None


def pin(request, vms, pinned):
    """Whether the panel leaves these VMs where they are. How many it changed."""
    changed = [vm for vm in vms if vm.pinned != pinned]
    for vm in changed:
        with audit_vm(request, vm, "not moved by the panel" if pinned else "may be moved by the panel"):
            type(vm).objects.filter(pk=vm.pk).update(pinned=pinned)
    return len(changed)


def set_restart(request, vms, wanted, group="", **more):
    """Whether these VMs are started on another host, a value of CHOICES, and in which redundancy group: its key, else that of their host; more: their
    failover_host_id, on_crash and pinned. How many it changed. Raises ValidationError when a group that keeps room has none for them."""
    homes_, open_, here = {}, {}, {}
    for host in {vm.compute for vm in vms}:
        cluster, groups = Cluster.of(host), groups_of(Cluster.of(host), host.pk)
        here[host.pk], homes_[host.pk] = {key(one) for one in groups}, (picked(cluster, host.pk, group or True) or "") if wanted else ""
        open_[host.pk] = key(everyone(groups)) if everyone(groups) else ""
        if group and wanted and not homes_[host.pk]:
            raise ValidationError(_("%(host)s is not in that redundancy group.") % {"host": host.name})
    # what a VM in the group that has all remembers of it stays
    values = {vm.pk: {"remote_restart": wanted, "redundancy_group": vm.redundancy_group if wanted is None and vm.remote_restart is None and vm.redundancy_group in here[vm.compute_id] else homes_[vm.compute_id], **more} for vm in vms}
    changed = [vm for vm in vms if any(getattr(vm, name) != value for name, value in values[vm.pk].items())]
    clusters, seen = {Cluster.of(host) for host in {vm.compute for vm in changed}} - {None}, set()
    for host in {vm.compute for vm in changed} if wanted is not False else ():
        hosts = spare.kept(host)
        if host.pk in seen or not hosts:
            continue
        seen |= {other.pk for other in hosts}
        found, mine = spare.read(hosts), [vm for vm in changed if vm.compute in hosts]
        if found is None:
            continue
        rules = spare.Rules(hosts)
        if spare.short(*found, rules):
            continue  # it is not kept now either
        for vm in mine:
            rules.put([vm.uuid], homes_[vm.compute_id] if wanted else open_[vm.compute_id])
        if "failover_host_id" in more:
            rules.own |= {vm.uuid: more["failover_host_id"] or vm.compute_id for vm in mine}
        if spare.short(*found, rules):
            raise ValidationError(_("The redundancy group keeps room for its VMs, and has none on the other hosts for: %(vms)s") % {"vms": ", ".join(sorted(vm.name for vm in mine))})
    for vm in changed:
        said = AUDITED[wanted] + (f", in {named(values[vm.pk]['redundancy_group'])[1]['name']}" if wanted and values[vm.pk]["redundancy_group"] and named(values[vm.pk]["redundancy_group"])[1] else "")
        if more.get("failover_host_id"):
            said += f", on {Compute.objects.get(pk=more['failover_host_id']).name}"
        if more.get("on_crash"):
            said += f", after a crash: {more['on_crash']}"
        if more.get("pinned"):
            said += ", not moved by the panel"
        with audit_vm(request, vm, f"redundancy: {said}"):
            type(vm).objects.filter(pk=vm.pk).update(**values[vm.pk])
    for cluster in clusters:
        ask_again(cluster)
    return len(changed)
