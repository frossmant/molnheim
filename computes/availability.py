"""A cluster's Availability page: its policy, the hosts' groups, the rules for VMs, and the hosts that were lost; and how that stands, for the cluster's
overview and the VM list."""
from urllib.parse import urlencode

from django.contrib import messages
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from libvirt import libvirtError

from admin.decorators import superuser_only
from instances.chosen import RuleForm, in_groups, named_few, scope_of, told
from logs.audit import audit
from molnheim.middleware import error_text, same_origin_referer
from operations import claims, jobs
from operations.utils import busy_message, words

from . import apart, bmc, elsewhere, focus, redundancy, rescue, spare
from . import inventory as fleet_tree
from .failover import behaviour, key as group_key
from .models import Cluster, Compute, RestartRule

READY, LOOK, STAYS, OFF = "ready", "look", "stays", "off"


def called(state):
    return {READY: _("Redundant"), LOOK: _("Not ready"), STAYS: _("Stays on its host"), OFF: _("Not redundant")}[state]


def standing(vms):
    """{VM: READY, LOOK, STAYS or OFF}: whether each would start again on another host. vms: with their hosts."""
    hosts, found = {vm.compute_id: vm.compute for vm in vms}, {}
    answers, trouble = {}, {}
    for host in hosts.values():
        if host.pk not in answers:
            answers[host.pk] = focus.answers([host])
            trouble[host.pk] = bool(bmc.trouble(host)) or not focus.beside(host)
    for vm in vms:
        answer = answers[vm.compute_id].get(vm.pk)
        if answer is None:  # a template
            continue
        found[vm.pk] = LOOK if answer.outside and not answer.on else STAYS if answer.stays and not answer.on else OFF if not answer.on else LOOK if trouble[vm.compute_id] or elsewhere.ready(vm) is False else READY
    return found


def summary(cluster, members):
    """{ready, look, on, none, all, short} for one line about the cluster. short: a group that is to keep room has none for some VMs of a host."""
    from instances.models import Instance

    states = list(standing(list(Instance.objects.filter(compute__in=members, is_template=False).select_related("compute"))).values())
    return {"overbooked": bool(cluster.pool_seen.get("wrong")), "free": cluster.pool_seen.get("free"), "all": len(states), "ready": states.count(READY), "look": states.count(LOOK), "on": states.count(READY) + states.count(LOOK), "none": states.count(STAYS) + states.count(OFF),
            "short": any(host.loss.get("short", host.loss.get("stuck")) for hosts in spare.rooms(cluster, members) for host in hosts)}


def at(cluster):
    return redirect(reverse("availability") + "?" + urlencode({"site": cluster.datacenter, "customer": cluster.customer, "cluster": cluster.name}))


def _cluster(request):
    navigation = fleet_tree.tree(request, list(Compute.objects.all()))
    if not navigation.get("active_cluster"):
        raise Http404
    return navigation, Cluster.objects.get(pk=navigation["active_cluster"])


@superuser_only
@require_GET
def page(request):
    navigation, cluster = _cluster(request)
    members = focus.members(cluster)
    losses = list(cluster.losses.select_related("compute")[:10])
    for row in losses:
        row.rows = rescue.history(row)
    apart.sync()
    placement = list(cluster.apart_rules.select_related("tag").prefetch_related("instances__compute", "hosts"))
    for rule in placement:
        rule.whom = told(rule) if scope_of(rule) != "instances" else ""
    return render(request, "computes/availability.html", {
        **navigation, "cluster": cluster, "members": members, "alone": len(members) < 2,
        "summary": summary(cluster, members), "losses": losses,
        "bmc_trouble": [(host, words(why)) for host in members if host.host_group and (why := bmc.trouble(host))],
        "restart_rules": _winners(cluster, list(cluster.restart_rules.select_related("tag"))), "crashes": Cluster.CRASHES,
        **redundancy.picture(cluster, members), "apart_rules": placement})


@superuser_only
@require_GET
def start_order(request):
    from power.models import Ups
    from power.views import order_of

    navigation, cluster = _cluster(request)
    members = focus.members(cluster)
    return render(request, "computes/start_order.html", {**navigation, "cluster": cluster, **order_of(members), "upses": Ups.objects.filter(hosts__in=members).distinct()})


@superuser_only
@require_http_methods(["GET", "POST"])
def save_tag_rule(request, pk):
    """What the VMs of the cluster with a tag, or in VM groups, do, or no longer: one rule for each."""
    cluster = get_object_or_404(Cluster, pk=pk)
    key = getattr(request, request.method).get("rule", "")
    rule = get_object_or_404(cluster.restart_rules.select_related("tag"), pk=key[:18]) if key.isdecimal() else None
    if request.method == "GET":
        return render(request, "computes/tag_rule.html", {"cluster": cluster, "form": RuleForm(None, cluster, [], ("group", "tag"), rule), "crashes": Cluster.CRASHES, "rule": rule, "groups": [(group_key(group), group["name"]) for group in cluster.redundancy] if len(cluster.redundancy) > 1 else []})
    if "order" in request.POST or "move" in request.POST:
        return _reorder(request, cluster)
    back = redirect(same_origin_referer(request, reverse("restart_rule", args=[cluster.pk])))
    if request.POST.get("delete", "").isdecimal():
        rule = get_object_or_404(cluster.restart_rules.select_related("tag"), pk=request.POST["delete"][:18])
        with audit(request, None, f"Cluster {cluster}", f"delete the restart rule for {rule.name}"), spare.keeping(cluster):
            rule.delete()
        focus.ask_again(cluster)
        return at(cluster)
    form = RuleForm(request.POST, cluster, [], ("group", "tag"))
    restart, crash = focus.chosen(request.POST.get("restart", "policy")), request.POST.get("on_crash", "")
    if not form.is_valid() or restart is None or restart[1] and focus.named(restart[1])[0] != cluster or crash not in ("", *dict(Cluster.CRASHES)):
        messages.error(request, _("Choose a VM group or a tag, and what its VMs do."))
        return back
    pinned = request.POST.get("pinned") == "on"
    if restart[0] is None and not crash and not pinned:
        messages.error(request, _("The rule would change nothing: choose at least one answer."))
        return back
    said = focus.AUDITED[restart[0]] + (f", in {focus.named(restart[1])[1]['name']}" if restart[1] else "") + (f", after a crash: {crash}" if crash else "") + (", not moved by the panel" if pinned else "")
    whom = {"tag": form.cleaned_data["tag"], "vm_groups": form.cleaned_data["vm_groups"]}
    same = cluster.restart_rules.filter(**whom).exclude(pk=rule.pk if rule else None).first()
    if rule and same:
        messages.error(request, _("There is a rule for %(name)s already.") % {"name": same.name})
        return back
    rule = rule or same or RestartRule(cluster=cluster, place=max(cluster.restart_rules.values_list("place", flat=True), default=0) + 1)
    rule.tag, rule.vm_groups, rule.restart, rule.on_crash, rule.pinned = whom["tag"], whom["vm_groups"], restart[0], crash, pinned
    rule.group = restart[1]
    with audit(request, None, f"Cluster {cluster}", f"restart rule for {rule.name}: {said}"), spare.keeping(cluster):
        rule.save()
    focus.ask_again(cluster)
    messages.success(request, _("Saved."))
    return at(cluster)


def _reorder(request, cluster):
    """The rules in the order that was dragged, order: their keys, or one a place up or down, move: up or down and its key."""
    rules = {str(rule.pk): rule for rule in cluster.restart_rules.select_related("tag")}
    keys, (way, _sep, key) = list(rules), request.POST.get("move", "").partition("-")
    if "order" in request.POST:
        asked = request.POST["order"].split(",")
        keys = asked if sorted(asked) == sorted(keys) else keys  # one was added or deleted meanwhile
    elif key in rules:
        here = keys.index(key)
        there = max(0, min(len(keys) - 1, here + (-1 if way == "up" else 1)))
        keys.insert(there, keys.pop(here))
    with audit(request, None, f"Cluster {cluster}", f"order of the restart rules: {', '.join(rules[key].name for key in keys)}"[:900]), spare.keeping(cluster):
        for place, key in enumerate(keys, 1):
            RestartRule.objects.filter(pk=key).update(place=place)
    focus.ask_again(cluster)
    return at(cluster)


def _winners(cluster, rules):
    """Gives each redundancy rule how many VMs it is for, and those of them that an earlier rule decides about (lost: [(names, that rule)])."""
    first = {}
    for rule in rules:
        vms, beaten = list(in_groups(rule.vm_groups).filter(is_template=False) if rule.vm_groups else rule.tag.instances.filter(is_template=False)), {}
        vms = [vm for vm in vms if cluster.contains(vm.compute)]
        rule.group_name = next((group["name"] for group in cluster.redundancy if rule.group and group_key(group) == rule.group), "")
        rule.count, rule.own = len(vms), [vm.name for vm in vms if vm.remote_restart is not None and rule.restart is not None]
        for vm in vms if rule.restart is not None else ():
            if vm.pk in first:
                if vm.remote_restart is None and (first[vm.pk].restart, first[vm.pk].group) != (rule.restart, rule.group):
                    beaten.setdefault(first[vm.pk], []).append(vm.name)
            else:
                first[vm.pk] = rule
        rule.lost = [(named_few(sorted(names)), other) for other, names in beaten.items()]
        rule.own = named_few(sorted(rule.own))
    return rules


@superuser_only
@require_POST
def try_failover(request, compute_id):
    """Forces one VM off and starts it on another host, as a crash would: the drill's real part."""
    from instances.models import Instance

    host = get_object_or_404(Compute, pk=compute_id)
    here = redirect(reverse("host_failure", args=[host.pk]))
    vm = get_object_or_404(Instance, pk=request.POST.get("vm", "")[:18] if request.POST.get("vm", "").isdecimal() else 0, compute=host, is_template=False)
    target = request.POST.get("target", "")
    if request.POST.get("name", "").strip() != vm.name:
        messages.error(request, _("Write the VM's name to try it: the VM is forced off."))
        return here
    try:
        op = jobs.submit("instance.try_elsewhere", request.user, {"instance": vm.pk, "source": host.pk, "target": int(target) if target.isdecimal() else 0},
                         request.POST.get("submission_key", ""))
    except claims.Busy as busy:
        messages.error(request, busy_message(busy, request.user))
    except Compute.DoesNotExist:
        messages.error(request, _("Choose a host"))
    except (ValueError, jobs.SubmissionConflict, libvirtError) as err:
        messages.error(request, error_text(request, err) if isinstance(err, libvirtError) else str(err))
    else:
        return redirect("operations:job", op.pk)
    return here


def drill(host, cluster, peers):
    """[(whether it is fine, text)]: all that the panel would need to act by itself if this host was lost, asked now."""
    rows = []
    if bmc.known(host):
        bmc.look(host)
    why = bmc.trouble(host)
    rows.append((not why, words(why) if why else _("Its BMC answers, so the panel can switch it off")))
    asked = [(peer, rescue.reached_by(peer, host)) for peer in peers]
    can = [peer.name for peer, answer in asked if answer is not None]
    rows.append((bool(can), _("These hosts can tell whether it is really gone: %(hosts)s") % {"hosts": ", ".join(can)} if can else
                 _("No other host can be asked over SSH whether it is really gone")))
    rows.append((False, _("It is in no redundancy group: none of its VMs starts elsewhere by itself")) if not host.host_group else (False, _("If it is lost, you switch it off and start its VMs elsewhere yourself")) if why else
                (True, _("After %(minutes)s minutes without an answer it is switched off and its VMs start elsewhere") % {"minutes": behaviour(cluster, host.pk).lost_after}))
    return rows
