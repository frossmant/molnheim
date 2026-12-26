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
from instances.chosen import RuleForm, scope_of, told
from logs.audit import audit
from molnheim.middleware import error_text, same_origin_referer
from operations import claims, jobs
from operations.utils import busy_message, words

from . import apart, bmc, elsewhere, focus, redundancy, rescue, spare
from . import inventory as fleet_tree
from .failover import behaviour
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
    """{ready, look, on, all, short} for one line about the cluster. short: a group that is to keep room has none for some VMs of a host."""
    from instances.models import Instance

    states = list(standing(list(Instance.objects.filter(compute__in=members, is_template=False).select_related("compute"))).values())
    return {"all": len(states), "ready": states.count(READY), "look": states.count(LOOK), "on": states.count(READY) + states.count(LOOK),
            "short": any(host.loss.get("stuck") for hosts in spare.rooms(cluster, members) for host in hosts)}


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
    from power.views import order_of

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
        "restart_rules": cluster.restart_rules.select_related("tag"), "crashes": Cluster.CRASHES,
        **order_of(members), **redundancy.picture(cluster, members), "apart_rules": placement})


@superuser_only
@require_http_methods(["GET", "POST"])
def save_tag_rule(request, pk):
    """What the VMs of the cluster with a tag, or in VM groups, do, or no longer: one rule for each."""
    cluster = get_object_or_404(Cluster, pk=pk)
    if request.method == "GET":
        return render(request, "computes/tag_rule.html", {"cluster": cluster, "form": RuleForm(None, cluster, [], ("group", "tag")), "crashes": Cluster.CRASHES})
    back = redirect(same_origin_referer(request, reverse("restart_rule", args=[cluster.pk])))
    if request.POST.get("delete", "").isdecimal():
        rule = get_object_or_404(cluster.restart_rules.select_related("tag"), pk=request.POST["delete"][:18])
        with audit(request, None, f"Cluster {cluster}", f"delete the restart rule for {rule.name}"):
            rule.delete()
        focus.ask_again(cluster)
        return at(cluster)
    form = RuleForm(request.POST, cluster, [], ("group", "tag"))
    restart, crash = request.POST.get("restart", "policy"), request.POST.get("on_crash", "")
    if not form.is_valid() or restart not in focus.CHOICES or crash not in ("", *dict(Cluster.CRASHES)):
        messages.error(request, _("Choose a VM group or a tag, and what its VMs do."))
        return back
    pinned = request.POST.get("pinned") == "on"
    if focus.CHOICES[restart] is None and not crash and not pinned:
        messages.error(request, _("The rule would change nothing: choose at least one answer."))
        return back
    said = focus.AUDITED[focus.CHOICES[restart]] + (f", after a crash: {crash}" if crash else "") + (", not moved by the panel" if pinned else "")
    whom = {"tag": form.cleaned_data["tag"], "vm_groups": form.cleaned_data["vm_groups"]}
    with audit(request, None, f"Cluster {cluster}", f"restart rule for {RestartRule(**whom).name}: {said}"):
        RestartRule.objects.update_or_create(cluster=cluster, **whom, defaults={"restart": focus.CHOICES[restart], "on_crash": crash, "pinned": pinned})
    focus.ask_again(cluster)
    messages.success(request, _("Saved."))
    return at(cluster)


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
