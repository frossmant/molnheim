"""A cluster's policy: which VMs are started on another host when they crash or their host is lost (computes.rescue). Those with remote restart turned
on (capacity scaling, as a new cluster is), or every one but those that are to stay on their host (high availability). Whichever it is, a crash stops the
VMs of the host: they are started again, not kept running. High availability wants an equal for every host, another of the cluster with as many CPUs and as
much memory, and keeps room on the others for the VMs of any one host (computes.spare)."""
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max, Q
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


def check(goal, hosts, other_rack=False, tolerate=1):
    """Refuses hosts that high availability cannot be promised with. None at all are no fault: they may come later."""
    if goal != Cluster.ALL or not hosts:
        return
    found = sizes(hosts)
    if unknown := [host.name for host in hosts if host.pk not in found]:
        raise ValidationError(_("The memory and CPUs of these hosts are not known, so high availability cannot be checked: %(hosts)s") % {"hosts": ", ".join(unknown)})
    if single := alone(hosts, found):
        raise ValidationError(_("High availability needs another host with the same memory and CPUs for each host. These have none: %(hosts)s") % {
            "hosts": ", ".join(f"{host.name} ({size(found[host.pk])})" for host in single)})
    lacking = spare.lacking(hosts, other_rack=other_rack, tolerate=tolerate)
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


def give(cluster, goal):
    if cluster.goal != goal:
        Cluster.objects.filter(pk=cluster.pk).update(goal=goal)
        ask_again(cluster)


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


def restarted(hosts):
    """The VMs of these hosts, all of one cluster, that are started on another host when they crash or their host is lost."""
    from instances.models import Instance

    wanted = Q(remote_restart=True) | Q(remote_restart=None) if hosts and available(hosts[0]) else Q(remote_restart=True)
    return Instance.objects.filter(wanted, compute__in=hosts, is_template=False).order_by("name")


def staying(hosts):
    from instances.models import Instance

    return Instance.objects.filter(compute__in=hosts, is_template=False, remote_restart=False).order_by("name")


CHOICES = {"policy": None, "on": True, "stay": False}  # what a VM's form sends
AUDITED = {None: "as the cluster policy", True: "on", False: "stay on its host"}


def set_restart(request, vms, wanted):
    """Whether these VMs are started on another host, a value of CHOICES; how many it changed. Raises ValidationError when high availability would
    not have room for them."""
    changed = [vm for vm in vms if vm.remote_restart != wanted]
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
            if spare.short(*found, rules):
                raise ValidationError(_("The cluster is for high availability, and has no room on the other hosts for what is to follow the policy now: %(vms)s") % {
                    "vms": ", ".join(sorted(vm.name for vm in changed if vm.remote_restart is False and cluster.contains(vm.compute)))})
    for vm in changed:
        with audit_vm(request, vm, f"remote restart: {AUDITED[wanted]}"):
            type(vm).objects.filter(pk=vm.pk).update(remote_restart=wanted)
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
        check(goal, hosts, cluster.other_rack, int(tolerate))
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
    else:
        with audit(request, None, f"Cluster {cluster}", words(goal) + (f", {tolerate} hosts may be lost" if goal == Cluster.ALL and tolerate != "1" else "")), transaction.atomic():
            if cluster.tolerate != int(tolerate):
                Cluster.objects.filter(pk=cluster.pk).update(tolerate=int(tolerate))
                ask_again(cluster)
            give(cluster, goal)
        messages.success(request, _("Saved."))
    return redirect(reverse("balance") + "?" + urlencode({"site": cluster.datacenter, "customer": cluster.customer, "cluster": cluster.name}))
