"""A cluster's policy: which VMs are started on another host when they crash or their host is lost (computes.rescue). Those with remote restart turned
on (capacity scaling, as a new cluster is), or every one but those that are to stay on their host (high availability). Whichever it is, a crash stops the
VMs of the host: they are started again, not kept running. High availability wants an equal for every host, another of the cluster with as many CPUs and as
much memory, and keeps room on the others for the VMs of any one host (computes.spare)."""
from typing import NamedTuple
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from admin.decorators import superuser_only
from logs.audit import audit, audit_vm

from . import spare
from .models import Cluster, Compute

SPREAD = 0.02  # of the memory, that two equal hosts may differ by


def chosen(data):
    """The policy a form sent; raises ValidationError. A form without it: capacity scaling."""
    goal = data.get("goal", Cluster.FULL)
    if goal not in dict(Cluster.GOALS):
        raise ValidationError(_("Choose the policy of the cluster."))
    return goal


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


def check(goal, hosts, failover=None, tolerate=1):
    """Refuses hosts that high availability cannot be promised with. None at all are no fault: they may come later."""
    if goal != Cluster.ALL or not hosts:
        return
    found = sizes(hosts)
    if unknown := [host.name for host in hosts if host.pk not in found]:
        raise ValidationError(_("The memory and CPUs of these hosts are not known, so high availability cannot be checked: %(hosts)s") % {"hosts": ", ".join(unknown)})
    if single := alone(hosts, found):
        raise ValidationError(_("High availability needs another host with the same memory and CPUs for each host. These have none: %(hosts)s") % {
            "hosts": ", ".join(f"{host.name} ({size(found[host.pk])})" for host in single)})
    lacking = spare.lacking(hosts, failover=failover or {}, tolerate=tolerate)
    if lacking is None:
        raise ValidationError(_("High availability needs all hosts of the cluster to answer, so that the room for their VMs can be checked."))
    if lacking:
        raise ValidationError(_("High availability needs room for the running VMs of each host on the others. Those of these hosts would not all fit: %(hosts)s") % {
            "hosts": ", ".join(host.name for host in lacking)})


def size(measure):
    return _("%(memory)s GiB, %(cpus)s CPUs") % {"memory": round(measure[0] / 2**30), "cpus": measure[1]}


def members(cluster):
    return [host for host in Compute.objects.filter(cluster=cluster.name).order_by("name") if cluster.contains(host)]


def unequal():
    """[{host, size}] for the Health page: hosts of a cluster for high availability that no other of it equals, as when one was added or changed."""
    rows = []
    for cluster in Cluster.objects.filter(goal=Cluster.ALL):
        hosts = members(cluster)
        found = measured(hosts)
        if len(found) == len(hosts):  # one not read yet may be the equal
            rows += [{"host": host, "size": size(found[host.pk])} for host in alone(hosts, found)]
    return rows


def ask_again(cluster):
    """What was found of its hosts was of other VMs: they are asked again at the worker's next pass."""
    Compute.objects.filter(pk__in=[host.pk for host in members(cluster)]).update(loss={}, loss_accepted="")
    from instances.models import Instance

    Instance.objects.filter(compute__in=members(cluster)).exclude(elsewhere={}).update(elsewhere={})


def give(cluster, goal):
    if cluster.goal != goal:
        Cluster.objects.filter(pk=cluster.pk).update(goal=goal)
        ask_again(cluster)


SAID = {"on_crash": "after a crash", "crash_others": "start other crashed VMs on their host", "on_hang": "a frozen VM", "failback": "move VMs back to a lost host"}


def words(goal):
    """As the audit log has it."""
    return f"policy: {'high availability' if goal == Cluster.ALL else 'capacity scaling'}"


def beside(host):
    """The other hosts of its cluster."""
    cluster = Cluster.of(host)
    return [other for other in members(cluster) if other.pk != host.pk] if cluster else []


def available(host):
    """Whether its cluster is for high availability."""
    cluster = Cluster.of(host)
    return bool(cluster) and cluster.goal == Cluster.ALL


class Answer(NamedTuple):
    on: bool  # started on another host when its own is lost, and when it crashes as crash says
    stays: bool
    crash: str  # Cluster.CRASHES; empty: it is left off
    tag: str = ""  # of the rule that says whether it is on


def answers(hosts, cluster=None):
    """{VM: Answer} for the VMs of these hosts, all of one cluster: what the VM itself says, else the first rule for one of its tags, else the policy."""
    from instances.models import Instance

    cluster = cluster or (Cluster.of(hosts[0]) if hosts else None)
    if cluster is None:
        return {}
    rules, found = list(cluster.restart_rules.select_related("tag")), {}
    tags = {}
    if rules:
        for vm, tag in Instance.tags.through.objects.filter(instance__compute__in=hosts, tag__in=[rule.tag_id for rule in rules]).values_list("instance", "tag"):
            tags.setdefault(vm, set()).add(tag)
    for pk, own, crash in Instance.objects.filter(compute__in=hosts, is_template=False).values_list("pk", "remote_restart", "on_crash"):
        mine = [rule for rule in rules if rule.tag_id in tags.get(pk, ())]
        said = next((rule for rule in mine if rule.restart is not None), None) if own is None else None
        wanted = own if own is not None else said.restart if said else None
        on = cluster.goal == Cluster.ALL if wanted is None else wanted
        stays = wanted is False
        crash = crash or next((rule.on_crash for rule in mine if rule.on_crash), "") or cluster.on_crash
        if not on:  # it is not to go anywhere
            crash = Cluster.HERE if cluster.crash_others or stays and cluster.goal == Cluster.ALL else ""
        found[pk] = Answer(on, stays, crash, said.tag.name if said else "")
    return found


def _of(hosts, test):
    from instances.models import Instance

    return Instance.objects.filter(pk__in=[pk for pk, answer in answers(hosts).items() if test(answer)]).order_by("name")


def restarted(hosts):
    """The VMs of these hosts, all of one cluster, that are started on another host when their host is lost."""
    return _of(hosts, lambda answer: answer.on)


def crashing(cluster, hosts):
    """[(VM, Cluster.CRASHES)]: the VMs of the cluster that are started again when they crash, and how."""
    from instances.models import Instance

    found = {pk: answer.crash for pk, answer in answers(hosts, cluster).items() if answer.crash}
    return [(vm, found[vm.pk]) for vm in Instance.objects.filter(pk__in=found).order_by("name")]


def staying(hosts):
    """Those that the panel moves to no other host."""
    return _of(hosts, lambda answer: answer.stays)


CHOICES = {"policy": None, "on": True, "stay": False}  # what a VM's form sends
AUDITED = {None: "as the cluster policy", True: "on", False: "stay on its host"}


def own_answers(data, vm):
    """{field: value} of the host a form chose for the VM alone and what is done when it crashes; raises ValidationError."""
    from .apart import forbidden

    found = {}
    if "on_crash" in data:
        if data["on_crash"] not in ("", *dict(Cluster.CRASHES)):
            raise ValidationError(_("Choose what is done when a VM crashes."))
        found["on_crash"] = data["on_crash"]
    if "failover_host" in data:
        host = next((host for host in [vm.compute, *beside(vm.compute)] if str(host.pk) == data["failover_host"]), None)
        if data["failover_host"] and host is None:
            raise ValidationError(_("Choose a host of the cluster."))
        if host and (rule := forbidden(vm.pk, host)):
            raise ValidationError(_("The rule %(rule)s does not let the VM run on %(host)s") % {"rule": rule.name, "host": host.name})
        found["failover_host_id"] = host.pk if host else None
    return found


def set_restart(request, vms, wanted, **more):
    """Whether these VMs are started on another host, a value of CHOICES; more: their failover_host_id and on_crash. How many it changed. Raises
    ValidationError when high availability would not have room for them."""
    values = {"remote_restart": wanted, **more}
    changed = [vm for vm in vms if any(getattr(vm, name) != value for name, value in values.items())]
    clusters = {Cluster.of(host) for host in {vm.compute for vm in changed}} - {None}
    if wanted is not False:
        for cluster in clusters:
            hosts = spare.kept(next(vm.compute for vm in changed if cluster.contains(vm.compute)))
            if (found := spare.read(hosts) if hosts else None) is None:
                continue
            rules = spare.Rules(hosts)
            if spare.short(*found, rules):
                continue  # it is not kept now either
            rules.stay -= {vm.uuid for vm in changed}
            if "failover_host_id" in more:
                rules.own |= {vm.uuid: more["failover_host_id"] or vm.compute_id for vm in changed}
            if spare.short(*found, rules):
                raise ValidationError(_("The cluster is for high availability, and has no room on the other hosts for what is to follow the policy now: %(vms)s") % {
                    "vms": ", ".join(sorted(vm.name for vm in changed if cluster.contains(vm.compute)))})
    for vm in changed:
        said = AUDITED[wanted]
        if more.get("failover_host_id"):
            said += f", on {Compute.objects.get(pk=more['failover_host_id']).name}"
        if more.get("on_crash"):
            said += f", after a crash: {more['on_crash']}"
        with audit_vm(request, vm, f"remote restart: {said}"):
            type(vm).objects.filter(pk=vm.pk).update(**values)
    for cluster in clusters:
        ask_again(cluster)
    return len(changed)


@superuser_only
@require_POST
def save(request, cluster_id):
    cluster = get_object_or_404(Cluster, pk=cluster_id)
    try:
        goal, hosts, tolerate = chosen(request.POST), members(cluster), request.POST.get("tolerate", str(cluster.tolerate))
        if tolerate not in [str(count) for count in range(1, max(2, min(len(hosts), 4)))]:
            raise ValidationError(_("Choose how many hosts may be lost at once: fewer than the cluster has."))
        check(goal, hosts, cluster.failover, int(tolerate))
        more = options(request.POST)
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
    else:
        said = [words(goal), *([f"{tolerate} hosts may be lost"] if goal == Cluster.ALL and tolerate != "1" else []),
                *([f"lost after {more['lost_after']} minutes"] if more.get("lost_after", cluster.lost_after) != cluster.lost_after else []),
                *(f"{label}: {value if isinstance(value, str) else 'on' if value else 'off'}" for name, label in SAID.items()
                  if (value := more.get(name, getattr(cluster, name))) != getattr(cluster, name))]
        with audit(request, None, f"Cluster {cluster}", ", ".join(said)), transaction.atomic():
            Cluster.objects.filter(pk=cluster.pk).update(**more)
            if cluster.tolerate != int(tolerate):
                Cluster.objects.filter(pk=cluster.pk).update(tolerate=int(tolerate))
                ask_again(cluster)
            give(cluster, goal)
        messages.success(request, _("Saved."))
    return redirect(reverse("availability") + "?" + urlencode({"site": cluster.datacenter, "customer": cluster.customer, "cluster": cluster.name}))
