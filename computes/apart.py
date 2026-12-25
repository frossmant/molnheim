"""Which VMs run where (ApartRule), and the groups of the hosts: what balancing, a host's maintenance, a start after a failure and a new VM's host go by.
VMs only for some hosts or groups are refused on any other. The other rules are kept as long as there is a way: rather two VMs on one host than one that is off."""
from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from django.views.decorators.http import require_POST

from admin.decorators import superuser_only
from instances.models import Instance
from logs.audit import audit
from molnheim.middleware import same_origin_referer
from django.urls import reverse
from vrtManager.util import OperationError

from . import focus, spare
from .models import ApartRule, Cluster, Compute


class Apart:
    """Where the VMs of the rules are, as a plan moves them."""

    def __init__(self, rules, places, groups=(), together=(), only=(), group_of=(), prefer=()):
        """rules, groups, together: [the VMs of each], to be on different hosts, in different groups, on one host; only and prefer: [(VMs, the hosts they may
        be on, or had better be)]; places: {VM: its host}; group_of: {host: its group}."""
        self.others, self.far, self.near, self.only, self.prefer = self._peers(rules), self._peers(groups), self._peers(together), {}, {}
        for members, hosts in prefer:
            for vm in members:
                self.prefer.setdefault(vm, []).append(set(hosts))
        for members, hosts in only:
            for vm in members:
                self.only[vm] = self.only[vm] & set(hosts) if vm in self.only else set(hosts)
        self.places, self.group_of = dict(places), dict(group_of)

    @staticmethod
    def _peers(rules):
        found = {}
        for members in rules:
            for vm in members:
                found.setdefault(vm, set()).update(set(members) - {vm})
        return found

    @classmethod
    def read(cls, **scope):
        kinds, hosts, named = {kind: [] for kind, _name in ApartRule.KINDS}, list(Compute.objects.only("pk", "host_group")), ApartRule.NAMED
        for rule in ApartRule.objects.filter(**scope).prefetch_related("instances", "hosts"):
            members = [vm.pk for vm in rule.instances.all()]
            fine = rule.names if rule.kind == ApartRule.PREFER else rule.allows
            kinds[rule.kind].append((members, [host.pk for host in hosts if fine(host)]) if rule.kind in named else members)
        members = {pk for kind, rules in kinds.items() for rule in rules for pk in (rule[0] if kind in named else rule)}
        return cls(kinds["hosts"], Instance.objects.filter(pk__in=members).values_list("pk", "compute_id"), kinds["groups"], kinds["together"], kinds["only"] + kinds["never"],
                   {host.pk: host.host_group for host in hosts}, kinds["prefer"])

    def copy(self):
        other = Apart((), self.places, group_of=self.group_of)
        other.others, other.far, other.near, other.only, other.prefer = self.others, self.far, self.near, self.only, self.prefer
        return other

    def allows(self, vm, host):
        return vm not in self.only or host in self.only[vm]

    def clashes(self, vm, host):
        """How many VMs stand against it on the host: those it is to be kept from there or in its group, those it belongs with elsewhere, and
        whether it had better be on another host."""
        group = self.group_of.get(host)
        return (sum(self.places.get(peer) == host for peer in self.others.get(vm, ()))
                + sum(self.places.get(peer) == host or bool(group) and self.group_of.get(self.places.get(peer)) == group for peer in self.far.get(vm, ()))
                + sum(self.places.get(peer) != host for peer in self.near.get(vm, ())) + (not self.allows(vm, host))
                + sum(host not in hosts for hosts in self.prefer.get(vm, ())))

    def crowds(self, vm, room, needs):
        """Whether what belongs with the VM and is still to be placed, needs: {VM: memory}, does not fit with it in the room."""
        return room < sum(needs.get(peer, 0) for peer in {vm, *self.near.get(vm, ())}) if self.near.get(vm) else False

    def move(self, vm, host):
        self.places[vm] = host


def neighbours(vm, host):
    """The names of the VMs on the host, or in its group, that a rule keeps vm from."""
    near = Q(compute=host)
    rules = ApartRule.objects.filter(instances=vm)
    if host.host_group:
        far = Instance.objects.filter(compute__host_group=host.host_group, compute__cluster=host.cluster, compute__datacenter=host.datacenter, compute__customer=host.customer)
        near = Q(compute=host) | Q(pk__in=far, apart_rules__in=rules.filter(kind=ApartRule.GROUPS))
    return sorted(Instance.objects.filter(near, apart_rules__in=rules.filter(kind__in=(ApartRule.HOSTS, ApartRule.GROUPS))).exclude(pk=vm.pk)
                  .distinct().values_list("name", flat=True))


def unwanted(rule, hosts):
    """The keys of the hosts that a new VM of the rule had better not be made on."""
    there, groups = {vm.compute_id for vm in rule.instances.all()}, {vm.compute.host_group for vm in rule.instances.all()} - {""}
    if rule.kind == ApartRule.TOGETHER:
        return {host.pk for host in hosts if there and host.pk not in there}
    if rule.kind in ApartRule.NAMED:
        return {host.pk for host in hosts if rule.names(host) == (rule.kind == ApartRule.NEVER)}
    return {host.pk for host in hosts if host.pk in there or rule.kind == ApartRule.GROUPS and host.host_group in groups}


def forbidden(vm, host):
    """The rule that keeps the VM off the host, or None. vm: its key or uuid."""
    rules = ApartRule.objects.filter(kind__in=ApartRule.MUST, **({"instances": vm} if isinstance(vm, int) else {"instances__uuid": vm}))
    return next((rule for rule in rules.prefetch_related("hosts").distinct() if not rule.allows(host)), None)


def refuse(vm, host):
    if rule := forbidden(vm, host):
        raise OperationError(gettext_noop("The rule %(rule)s does not let the VM run on %(host)s"), rule=rule.name, host=host.name)


def broken():
    """[{rule, host, vms: [its VMs there]}]: where a rule is not kept: a host or group with too many, each host of those that belong together, or one
    that is not for them."""
    found = []
    for rule in ApartRule.objects.select_related("cluster").prefetch_related("instances__compute", "hosts"):
        there = {}
        for vm in rule.instances.all():
            there.setdefault(vm.compute.host_group if rule.kind == ApartRule.GROUPS and vm.compute.host_group else vm.compute_id, []).append(vm)
        found += [{"rule": rule, "host": vms[0].compute, "vms": vms} for vms in there.values() if (
            len(there) > 1 if rule.kind == ApartRule.TOGETHER else not rule.allows(vms[0].compute) if rule.kind in ApartRule.NAMED else len(vms) > 1)]
    return found


def section(cluster, members):
    """What the cluster's Balance page shows of its rules."""
    vms = Instance.objects.filter(compute__in=members, is_template=False).order_by("name")
    return {"apart_rules": cluster.apart_rules.prefetch_related("instances__compute", "hosts"), "apart_vms": vms, "apart_cluster": cluster.pk, "apart_kinds": ApartRule.KINDS,
            "group_hosts": members, "groups": (names := sorted({host.host_group for host in members} - {""})),
            "group_targets": [(name, [(to, to in cluster.failover.get(name, [])) for to in names]) for name in names] if len(names) > 1 else []}


@require_POST
@superuser_only
def save_groups(request, pk):
    """The group of each host of the cluster, and the groups that each fails over to."""
    cluster = get_object_or_404(Cluster, pk=pk)
    back = redirect(same_origin_referer(request, reverse("balance")) + "#groups")
    hosts = [host for host in Compute.objects.order_by("name") if cluster.contains(host)]
    before = {host.pk: host.host_group for host in hosts}
    for host in hosts:
        host.host_group = request.POST.get(f"group-{host.pk}", host.host_group).strip()[:40]
    names = sorted({host.host_group for host in hosts} - {""})
    failover = {name: chosen for name in names if (chosen := [to for to in names if to in request.POST.getlist(f"to-{name}")])}
    if cluster.goal == Cluster.ALL and (failover, {host.pk: host.host_group for host in hosts}) != (cluster.failover, before) and (
            lacking := spare.lacking(hosts, failover=failover)):
        messages.error(request, _("The cluster is for high availability, and with these groups the VMs of these hosts would not all fit elsewhere: %(hosts)s") % {
            "hosts": ", ".join(host.name for host in lacking)})
        return back
    told = "; ".join(f"{name}: {', '.join(host.name for host in hosts if host.host_group == name)} → {', '.join(failover.get(name, ['any host']))}" for name in names)
    with audit(request, None, f"Cluster {cluster}", f"host groups: {told or 'none'}"), transaction.atomic():
        for host in hosts:
            Compute.objects.filter(pk=host.pk).update(host_group=host.host_group)
        Cluster.objects.filter(pk=cluster.pk).update(failover=failover)
        focus.ask_again(cluster)
    messages.success(request, _("Saved."))
    return back


@require_POST
@superuser_only
def save_rule(request, pk):
    cluster = get_object_or_404(Cluster, pk=pk)
    back = redirect(same_origin_referer(request, reverse("balance")) + "#apart")
    chosen = [value for value in request.POST.getlist("rule") if value.isdecimal() and len(value) <= 18]
    if "delete" in request.POST:
        rule = get_object_or_404(cluster.apart_rules, pk=chosen[0] if chosen else 0)
        with audit(request, None, f"Cluster {cluster}", f"delete placement rule {rule.name}"):
            rule.delete()
        return back
    name = request.POST.get("name", "").strip()[:80]
    hosts = [host.pk for host in Compute.objects.prefetch_related("tags") if cluster.contains(host)]
    keys = [value for value in request.POST.getlist("vm") if value.isdecimal() and len(value) <= 18]
    vms = list(Instance.objects.filter(pk__in=keys, compute__in=hosts, is_template=False))
    kind = request.POST.get("kind", ApartRule.HOSTS)
    if kind not in dict(ApartRule.KINDS):
        raise Http404
    if not name or len(vms) < (1 if kind in ApartRule.NAMED else 2):
        messages.error(request, _("Name the rule and choose at least one VM of the cluster.") if kind in ApartRule.NAMED else
                       _("Name the rule and choose at least two VMs of the cluster."))
        return back
    where = request.POST.getlist("where") if kind in ApartRule.NAMED else []
    on = [host for host in Compute.objects.filter(pk__in=hosts) if f"host-{host.pk}" in where]
    groups = sorted({host.host_group for host in Compute.objects.filter(pk__in=hosts).exclude(host_group="")} & {value.removeprefix("group-") for value in where if value.startswith("group-")})
    if kind in ApartRule.NAMED and not on and not groups:
        messages.error(request, _("Choose the hosts or groups of the rule."))
        return back
    if kind == ApartRule.GROUPS and not Compute.objects.filter(pk__in=hosts).exclude(host_group="").exists():
        messages.error(request, _("The hosts of the cluster have no groups yet."))
        return back
    places = f" on {', '.join([*(host.name for host in on), *groups])}" if kind in ApartRule.NAMED else ""
    with audit(request, None, f"Cluster {cluster}", f"placement rule {name} ({kind}{places}): {', '.join(sorted(vm.name for vm in vms))}"), transaction.atomic():
        rule = cluster.apart_rules.create(name=name, kind=kind, groups=groups)
        rule.instances.set(vms)
        rule.hosts.set(on)
        focus.ask_again(cluster)
    if kind in ApartRule.MUST:
        rules = spare.Rules(list(Compute.objects.filter(pk__in=hosts).order_by("name")))
        if bound := sorted(vm.name for vm in vms if vm.uuid not in rules.stay and rules.bound(vm.uuid, vm.compute_id)):
            messages.warning(request, _("With this rule, these VMs have no other host to start on and wait if theirs is lost: %(vms)s") % {"vms": ", ".join(bound)})
    if cluster.goal == Cluster.ALL and (lacking := spare.lacking([host for host in Compute.objects.filter(pk__in=hosts)])):
        messages.warning(request, _("With this rule, the VMs of these hosts would not all fit elsewhere if one was lost: %(hosts)s") % {"hosts": ", ".join(host.name for host in lacking)})
    messages.success(request, _("The rule holds from now on. Balancing moves VMs that are not where it wants them."))
    return back
