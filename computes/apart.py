"""Which VMs run where (ApartRule), and the groups of the hosts: what balancing, a host's maintenance, a start after a failure and a new VM's host go by.
VMs only for some hosts or groups are refused on any other. The other rules are kept as long as there is a way: rather two VMs on one host than one that is off."""
from django.contrib import messages
from django.db import transaction
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from django.views.decorators.http import require_http_methods

from admin.decorators import superuser_only
from instances import chosen
from instances.models import Instance
from logs.audit import audit
from molnheim.middleware import same_origin_referer
from django.urls import reverse
from vrtManager.util import OperationError

from . import focus, spare
from .failover import key as group_key
from .models import ApartRule, Cluster, Compute
from .redundancy import everywhere, recovery, standing_by


def sync():
    """Gives the rules for a tag or VM groups the VMs that these have now: whatever asks for a rule's VMs finds them there."""
    for rule in ApartRule.objects.filter(~Q(vm_groups=[]) | Q(tag__isnull=False)).select_related("cluster"):
        now = {vm.pk for vm in chosen.vms_of(rule).select_related("compute") if rule.cluster.contains(vm.compute)}
        if now != set(rule.instances.values_list("pk", flat=True)):
            rule.instances.set(now)


class Apart:
    """Where the VMs of the rules are, as a plan moves them."""

    def __init__(self, rules, places, groups=(), together=(), only=(), group_of=(), prefer=(), idle=(), closed=(), homes=(), rests=()):
        """rules, groups, together: [the VMs of each], to be on different hosts, in different groups, on one host; only and prefer: [(VMs, the hosts they may
        be on, or had better be)]; places: {VM: its host}; group_of: {host: its group}; idle: the hosts that stand by; closed: of these the ones
        at a DR site, where no plan but a rescue moves a VM; homes: {VM: the hosts of its redundancy group}, which it had better not leave; rests: {VM: those of them that stand by for it}."""
        self.others, self.far, self.near, self.only, self.prefer = self._peers(rules), self._peers(groups), self._peers(together), {}, {}
        for members, hosts in prefer:
            for vm in members:
                self.prefer.setdefault(vm, []).append(set(hosts))
        for members, hosts in only:
            for vm in members:
                self.only[vm] = self.only[vm] & set(hosts) if vm in self.only else set(hosts)
        self.places, self.group_of, self.idle, self.closed, self.homes = dict(places), dict(group_of), set(idle), set(closed), dict(homes)
        self.rests = dict(rests)

    @staticmethod
    def _peers(rules):
        found = {}
        for members in rules:
            for vm in members:
                found.setdefault(vm, set()).update(set(members) - {vm})
        return found

    @classmethod
    def read(cls, **scope):
        sync()
        kinds, hosts, named = {kind: [] for kind, _name in ApartRule.KINDS}, list(Compute.objects.only("pk", "host_group", "host_groups")), ApartRule.NAMED
        for rule in ApartRule.objects.filter(**scope).prefetch_related("instances", "hosts"):
            members = [vm.pk for vm in rule.instances.all()]
            fine = rule.names if rule.kind == ApartRule.PREFER else rule.allows
            kinds[rule.kind].append((members, [host.pk for host in hosts if fine(host)]) if rule.kind in named else members)
        members = {pk for kind, rules in kinds.items() for rule in rules for pk in (rule[0] if kind in named else rule)}
        return cls(kinds["hosts"], Instance.objects.filter(pk__in=members).values_list("pk", "compute_id"), kinds["groups"], kinds["together"], kinds["only"] + kinds["never"],
                   {host.pk: host.host_group for host in hosts}, kinds["prefer"], everywhere(standing_by), everywhere(recovery), focus.homes(), focus.rests())

    def copy(self):
        other = Apart((), self.places, group_of=self.group_of, idle=self.idle, closed=self.closed, homes=self.homes, rests=self.rests)
        other.others, other.far, other.near, other.only, other.prefer = self.others, self.far, self.near, self.only, self.prefer
        return other

    def allows(self, vm, host):
        return vm not in self.only or host in self.only[vm]

    def clashes(self, vm, host):
        """How many VMs stand against it on the host: those it is to be kept from there or in its group, those it belongs with elsewhere, and
        whether it had better be on another host, as when this one stands by for others."""
        group = self.group_of.get(host)
        return (sum(self.places.get(peer) == host for peer in self.others.get(vm, ()))
                + sum(self.places.get(peer) == host or bool(group) and self.group_of.get(self.places.get(peer)) == group for peer in self.far.get(vm, ()))
                + sum(self.places.get(peer) != host for peer in self.near.get(vm, ())) + (not self.allows(vm, host))
                + sum(host not in hosts for hosts in self.prefer.get(vm, ())) + (host in self.idle or host in self.rests.get(vm, ())) + self.leaves(vm, host))

    def leaves(self, vm, host):
        """Whether the host is not in the VM's redundancy group."""
        return vm in self.homes and host not in self.homes[vm]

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
        found += [{"rule": rule, "host": vms[0].compute, "vms": sorted(vms, key=lambda vm: vm.name)} for vms in there.values() if (
            len(there) > 1 if rule.kind == ApartRule.TOGETHER else not rule.allows(vms[0].compute) if rule.kind in ApartRule.NAMED else len(vms) > 1)]
    return found


@require_http_methods(["GET", "POST"])
@superuser_only
def save_rule(request, pk):
    cluster = get_object_or_404(Cluster, pk=pk)
    from .availability import at

    key = getattr(request, request.method).get("rule", "")
    rule = get_object_or_404(cluster.apart_rules, pk=key[:18]) if key.isdecimal() else None
    if request.method == "GET":
        members = focus.members(cluster)
        return render(request, "computes/placement_rule.html", {
            "cluster": cluster, "kinds": ApartRule.KINDS, "hosts": members, "groups": sorted({name for host in members for name in host.host_groups}),
            "form": chosen.RuleForm(None, cluster, members, ("instances", "group", "tag"), rule), "rule": rule, "where": [*(f"group-{name}" for name in rule.groups), *(f"host-{host.pk}" for host in rule.hosts.all())] if rule else []})
    back = redirect(same_origin_referer(request, reverse("keep_apart", args=[cluster.pk])))
    if "delete" in request.POST:
        rule = rule or get_object_or_404(cluster.apart_rules, pk=0)
        with audit(request, None, f"Cluster {cluster}", f"delete placement rule {rule.name}"):
            rule.delete()
        return at(cluster)
    name = request.POST.get("name", "").strip()[:80]
    hosts = [host.pk for host in Compute.objects.prefetch_related("tags") if cluster.contains(host)]
    form = chosen.RuleForm(request.POST, cluster, hosts, ("instances", "group", "tag"))
    vms = list(form.vms().filter(compute__in=hosts)) if form.is_valid() else []
    by_itself = form.is_valid() and form.cleaned_data["scope"] != "instances"  # its VMs come and go
    kind = request.POST.get("kind", ApartRule.HOSTS)
    if kind not in dict(ApartRule.KINDS):
        raise Http404
    if not name or not by_itself and len(vms) < (1 if kind in ApartRule.NAMED else 2):
        messages.error(request, _("Name the rule and choose at least one VM of the cluster.") if kind in ApartRule.NAMED else
                       _("Name the rule and choose at least two VMs of the cluster."))
        return back
    where = request.POST.getlist("where") if kind in ApartRule.NAMED else []
    on = [host for host in Compute.objects.filter(pk__in=hosts) if f"host-{host.pk}" in where]
    groups = sorted({name for host in Compute.objects.filter(pk__in=hosts) for name in host.host_groups} & {value.removeprefix("group-") for value in where if value.startswith("group-")})
    if kind in ApartRule.NAMED and not on and not groups:
        messages.error(request, _("Choose the hosts or sides of the rule."))
        return back
    if kind == ApartRule.GROUPS and Compute.objects.filter(pk__in=hosts).exclude(host_group="").values("host_group").distinct().count() < 2:
        messages.error(request, _("The cluster has no redundancy group with sides yet."))
        return back
    places = f" on {', '.join([*(host.name for host in on), *groups])}" if kind in ApartRule.NAMED else ""
    with audit(request, None, f"Cluster {cluster}", f"placement rule {name} ({kind}{places}): {', '.join(sorted(vm.name for vm in vms))}"), transaction.atomic():
        rule = rule or cluster.apart_rules.model(cluster=cluster)
        rule.name, rule.kind, rule.groups, rule.tag, rule.vm_groups = name, kind, groups, form.cleaned_data["tag"], form.cleaned_data["vm_groups"]
        rule.save()
        rule.instances.set(vms)
        rule.hosts.set(on)
        focus.ask_again(cluster)
    if kind in ApartRule.MUST:
        rules = spare.Rules(focus.members(cluster), {group_key(group) for group in cluster.redundancy})
        if bound := sorted(vm.name for vm in vms if vm.uuid in rules.home and rules.bound(vm.uuid, vm.compute_id)):
            messages.warning(request, _("With this rule, these VMs have no other host to start on and wait if theirs is lost: %(vms)s") % {"vms": ", ".join(bound)})
    if lacking := spare.tight(cluster, focus.members(cluster)):
        messages.warning(request, _("With this rule, the VMs of these hosts would not all fit elsewhere if one was lost: %(hosts)s") % {"hosts": ", ".join(host.name for host in lacking)})
    messages.success(request, _("The rule holds from now on. Balancing moves VMs that are not where it wants them."))
    return at(cluster)
