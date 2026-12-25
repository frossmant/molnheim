"""A cluster's policy: which VMs are to have room on the other hosts when one is emptied or crashes. Those with remote restart turned on (capacity
scaling, as a new cluster is), or every one (high availability). Whichever it is, a crash stops the VMs of the host: they are started again, not kept
running. High availability wants an equal for every host: another of the cluster with as many CPUs and as much memory, which can take all that it carried."""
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


def check(goal, hosts):
    """Refuses hosts that high availability cannot be promised with. None at all are no fault: they may come later."""
    if goal != Cluster.ALL or not hosts:
        return
    found = sizes(hosts)
    if unknown := [host.name for host in hosts if host.pk not in found]:
        raise ValidationError(_("The memory and CPUs of these hosts are not known, so high availability cannot be checked: %(hosts)s") % {"hosts": ", ".join(unknown)})
    if single := alone(hosts, found):
        raise ValidationError(_("High availability needs another host with the same memory and CPUs for each host. These have none: %(hosts)s") % {
            "hosts": ", ".join(f"{host.name} ({size(found[host.pk])})" for host in single)})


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
    """The VMs of these hosts that have remote restart."""
    from instances.models import Instance

    return Instance.objects.filter(compute__in=hosts, remote_restart=True, is_template=False).order_by("name")


def set_restart(request, vms, on):
    """Turns remote restart of these VMs on or off; how many it changed."""
    changed = [vm for vm in vms if vm.remote_restart != on]
    for vm in changed:
        with audit_vm(request, vm, f"{'enable' if on else 'disable'} remote restart"):
            type(vm).objects.filter(pk=vm.pk).update(remote_restart=on)
    for cluster in {Cluster.of(host) for host in {vm.compute for vm in changed}} - {None}:
        if cluster.goal == Cluster.FULL:
            ask_again(cluster)
    return len(changed)


@superuser_only
@require_POST
def save(request, cluster_id):
    cluster = get_object_or_404(Cluster, pk=cluster_id)
    try:
        goal = chosen(request.POST)
        check(goal, members(cluster))
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
    else:
        with audit(request, None, f"Cluster {cluster}", words(goal)), transaction.atomic():
            give(cluster, goal)
        messages.success(request, _("Saved."))
    return redirect(reverse("balance") + "?" + urlencode({"site": cluster.datacenter, "customer": cluster.customer, "cluster": cluster.name}))
