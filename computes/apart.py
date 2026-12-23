"""VMs kept on different hosts (ApartRule): what balancing, a host's maintenance and a new VM's host go by."""
from django.contrib import messages
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from admin.decorators import superuser_only
from instances.models import Instance
from logs.audit import audit
from molnheim.middleware import same_origin_referer
from django.urls import reverse
from .models import ApartRule, Cluster, Compute


class Apart:
    """Where the VMs of the rules are, as a plan moves them."""

    def __init__(self, rules, places):
        """rules: [the VMs of each]; places: {VM: its host}."""
        self.others = {}
        for members in rules:
            for vm in members:
                self.others.setdefault(vm, set()).update(set(members) - {vm})
        self.places = dict(places)

    @classmethod
    def read(cls, **scope):
        rules = [[vm.pk for vm in rule.instances.all()] for rule in ApartRule.objects.filter(**scope).prefetch_related("instances")]
        members = {pk for rule in rules for pk in rule}
        return cls(rules, Instance.objects.filter(pk__in=members).values_list("pk", "compute_id"))

    def copy(self):
        other = Apart((), self.places)
        other.others = self.others
        return other

    def clashes(self, vm, host):
        """How many VMs it is to be kept from are on the host."""
        return sum(self.places.get(peer) == host for peer in self.others.get(vm, ()))

    def move(self, vm, host):
        self.places[vm] = host


def neighbours(vm, host):
    """The names of the VMs on the host that a rule keeps vm from."""
    return sorted(Instance.objects.filter(apart_rules__instances=vm, compute=host).exclude(pk=vm.pk).distinct().values_list("name", flat=True))


def broken():
    """[(rule, host, [its VMs there])]: the VMs of a rule that are on one host."""
    crowded = ApartRule.objects.values("pk", "instances__compute").annotate(n=Count("instances")).filter(n__gt=1)
    rules = {rule.pk: rule for rule in ApartRule.objects.select_related("cluster").prefetch_related("instances")}
    hosts = Compute.objects.in_bulk([row["instances__compute"] for row in crowded])
    return [{"rule": rules[row["pk"]], "host": hosts[row["instances__compute"]],
             "vms": [vm for vm in rules[row["pk"]].instances.all() if vm.compute_id == row["instances__compute"]]}
            for row in crowded if row["pk"] in rules and row["instances__compute"] in hosts]


def section(cluster, members):
    """What the cluster's Balance page shows of its rules."""
    vms = Instance.objects.filter(compute__in=members, is_template=False).order_by("name")
    return {"apart_rules": cluster.apart_rules.prefetch_related("instances__compute"), "apart_vms": vms, "apart_cluster": cluster.pk}


@require_POST
@superuser_only
def save_rule(request, pk):
    cluster = get_object_or_404(Cluster, pk=pk)
    back = redirect(same_origin_referer(request, reverse("balance")) + "#apart")
    chosen = [value for value in request.POST.getlist("rule") if value.isdecimal() and len(value) <= 18]
    if "delete" in request.POST:
        rule = get_object_or_404(cluster.apart_rules, pk=chosen[0] if chosen else 0)
        with audit(request, None, f"Cluster {cluster}", f"delete keep-apart rule {rule.name}"):
            rule.delete()
        return back
    name = request.POST.get("name", "").strip()[:80]
    hosts = [host.pk for host in Compute.objects.prefetch_related("tags") if cluster.contains(host)]
    keys = [value for value in request.POST.getlist("vm") if value.isdecimal() and len(value) <= 18]
    vms = list(Instance.objects.filter(pk__in=keys, compute__in=hosts, is_template=False))
    if not name or len(vms) < 2:
        messages.error(request, _("Name the rule and choose at least two VMs of the cluster."))
        return back
    with audit(request, None, f"Cluster {cluster}", f"keep apart {name}: {', '.join(sorted(vm.name for vm in vms))}"):
        rule = cluster.apart_rules.create(name=name)
        rule.instances.set(vms)
    messages.success(request, _("The VMs are kept on different hosts from now on."))
    return back
