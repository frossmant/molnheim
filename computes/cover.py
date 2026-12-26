"""What each VM is protected by, side by side: backups, snapshots, its redundancy group and its place in the start order. A page of a
cluster, of an organization or of all, and one of a VM; each part is set where it always was, and is only told of here."""
import json

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from admin.decorators import superuser_only
from accounts.rights import in_vm_group
from instances.chosen import group_choices, scope_of, twice
from instances.models import Instance, SnapshotPolicy
from logs.audit import audit
from operations.utils import words
from power.models import StartOrder

from . import availability, bmc, focus
from .failover import group_of
from .models import Cluster, Compute

GOOD, LOOK, BAD, NONE = "good", "look", "bad", "none"
SHOWN = ("gaps", "backup", "snapshots", "redundancy", "order")


def _schedules(model, wanted):
    """{VM: the names of the schedules in use that are for it}."""
    found = {}
    for policy in model.objects.filter(enabled=True).order_by("name"):
        for pk in policy.vms().filter(pk__in=wanted).values_list("pk", flat=True):
            found.setdefault(pk, []).append(policy)
    return found


def _backup(row, policies, anywhere):
    from molnheim.common_tags import when

    names = [policy.name for policy in policies]
    if row.point is None:
        if not anywhere:
            return NONE, _("Not set up"), _("Nothing is backed up yet: there is no backup target."), []
        return (LOOK, _("None yet"), "", names) if policies else (BAD, _("None"), _("No schedule backs it up."), [])
    taken = when(row.point.created_at)
    if row.overdue:
        return LOOK, _("Overdue"), taken, names
    return (GOOD, taken, "", names) if policies else (LOOK, taken, _("No schedule: the next one is by hand."), [])


def _last_runs(vms):
    """{VM: the last run of a schedule for it}, of those without a new enough backup."""
    from vmbackups.models import BackupRun

    found = {}
    for run in BackupRun.objects.filter(instance__in=vms, policy__enabled=True).select_related("operation", "policy").order_by("day", "pk"):
        found[run.instance_id] = run
    return found


def _why_backup(vm, row, run, policies, cluster):
    """(why it has no new enough backup, [(address, label, whether it leaves the side of the page)] to put it right)"""
    from vmbackups.models import BackupRun

    if not policies:
        return [], [(reverse("cover_add", args=[cluster.pk, "backup"]) + f"?vm={vm.pk}", KINDS["backup"], False)]
    told, links = [], []
    if run and run.outcome != BackupRun.SUCCEEDED:
        told.append(f"{run.policy.name}, {run.day:%Y-%m-%d}: {run.outcome_label}" + (f". {reason}" if (reason := words(run.reason)) else ""))
        if run.operation_id:
            links.append((reverse("operations:job", args=[run.operation_id]), _("Job"), True))
    elif row.overdue:
        told.append(_("Its schedule did not back it up the last time."))
    if row.upcoming:
        told.append(_("The next one starts %(time)s.") % {"time": f"{timezone.localtime(row.upcoming):%Y-%m-%d %H:%M}"})
    return told, links + [(reverse("vmbackups:policy", args=[policy.pk]), policy.name, False) for policy in policies]


def _why_redundancy(vm, stands, answer, cluster, group):
    """The same of why it does not start again on another host."""
    from instances import restart_copy

    own = (reverse("instances:instance", args=[vm.pk]) + "#options", _("Settings of the VM"), True)
    there = (reverse("availability") + "?" + urlencode({"site": cluster.datacenter, "customer": cluster.customer, "cluster": cluster.name}), _("Availability"), True)
    if answer is None:
        return [], []
    if answer.outside:
        home = focus.named(vm.redundancy_group)[1]
        return [_("It was added to the group %(group)s, which its host is not in.") % {"group": home["name"] if home else ""}], [own]
    if group is None:
        return [_("Its host is in no redundancy group.")], [there]
    if stands == availability.LOOK:
        told = [text for good, text in restart_copy.state(vm) if good is False]
        trouble = words(bmc.trouble(vm.compute))
        return [trouble, *told] if trouble else told, [there if trouble else own]
    if vm.remote_restart is False:
        return [_("It is turned off in its settings.")], [own]
    if answer.tag:
        return [_("The rule for %(name)s says so.") % {"name": answer.tag}], [there]
    if vm.remote_restart is None:
        return [_("The group %(group)s is only for the VMs that are added to it.") % {"group": group["name"]}], [own]
    return [], [own]


def rows(vms, cluster):
    """The VMs, all of the cluster, with cover: {backup, snapshots, redundancy, order}, each (state, what it is in a word or two, more of it, the schedules)."""
    from vmbackups.models import BackupPolicy, BackupTarget
    from vmbackups.utils import pending_deletes
    from vmbackups.views import protection

    keys, anywhere = [vm.pk for vm in vms], BackupTarget.objects.exists()
    backups, snapshots = _schedules(BackupPolicy, keys), _schedules(SnapshotPolicy, keys)
    by_key = {vm.pk: vm for vm in vms}
    latest = {row.vm.pk: row for row in protection(members=keys, schedules=[(policy, by_key[pk]) for pk, found in backups.items() for policy in found],
                                                   deleting=pending_deletes())["coverage"]}
    standing, answers = availability.standing(vms), focus.answers(list({vm.compute_id: vm.compute for vm in vms}.values()), cluster)
    runs = _last_runs([pk for pk, row in latest.items() if backups.get(pk) and (row.overdue or not row.point)])
    order = {row.instance_id: row for row in StartOrder.objects.filter(instance__in=keys)}
    homes = {host.pk: group["name"] for host in {vm.compute for vm in vms} if (group := group_of(cluster, host.pk))}
    for vm in vms:
        stands, place = standing.get(vm.pk), order.get(vm.pk)
        home = homes.get(vm.compute_id, "")
        redundant = {availability.READY: (GOOD, home), availability.LOOK: (LOOK, _("It would not start on another host now.")),
                     availability.STAYS: (NONE, "")}.get(stands, (NONE, ""))
        vm.cover = {
            "backup": _backup(latest[vm.pk], backups.get(vm.pk, []), anywhere),
            "snapshots": (GOOD, _("Scheduled"), "", [policy.name for policy in snapshots[vm.pk]]) if vm.pk in snapshots else (NONE, _("None"), "", []),
            "redundancy": (redundant[0], availability.called(stands or availability.OFF), redundant[1], []),
            "order": (GOOD, _("Number %(number)s") % {"number": place.place}, "", []) if place else (NONE, _("No number"), _("It is not started by the panel when its host has restarted."), []),
        }
        vm.schedules = {"backup": backups.get(vm.pk, []), "snapshots": snapshots.get(vm.pk, [])}
        vm.why = {"backup": _why_backup(vm, latest[vm.pk], runs.get(vm.pk), vm.schedules["backup"], cluster) if anywhere and vm.cover["backup"][0] in (LOOK, BAD) else ([], []),
                  "redundancy": ([], []) if stands == availability.READY else _why_redundancy(vm, stands, answers.get(vm.pk), cluster, group_of(cluster, vm.compute_id))}
        vm.gaps = [key for key, part in vm.cover.items() if part[0] in (LOOK, BAD)]
    return vms


def _titles():
    return {"backup": _("Backups"), "snapshots": _("Snapshots"), "redundancy": _("Redundancy"), "order": _("Start order")}


def everywhere(hosts):
    """The VMs of these hosts, of whatever clusters, with cover, sorted by name; each with its cluster (home)."""
    fleet, found = list(Compute.objects.prefetch_related("tags")), []
    wanted = {host.pk for host in hosts}
    for cluster in Cluster.objects.all():
        members = [host for host in fleet if host.pk in wanted and cluster.contains(host)]
        vms = list(Instance.objects.filter(compute__in=members, is_template=False).select_related("compute").order_by("name")) if members else []
        for vm in rows(vms, cluster) if vms else ():
            vm.home = cluster
            found.append(vm)
    return sorted(found, key=lambda vm: (vm.name.casefold(), vm.pk))


def _groups():
    """[(value of the scope, (cluster, path))] of all VM groups."""
    clusters = {cluster.pk: cluster for cluster in Cluster.objects.all()}
    return [("group:" + value, (clusters[pair[0]], pair[1])) for value, _label in group_choices() if (pair := json.loads(value))[0] in clusters]


@never_cache
@superuser_only
@require_GET
def page(request):
    """The VMs of a cluster, or of a VM group in it, or with scope= those of an organization or of all."""
    from vmbackups.views import backup_tabs

    navigation, cluster = {"physical_query": "", "scope_title": ""}, None
    if "cluster" in request.GET:
        navigation, cluster = availability._cluster(request)
        vms, place = rows(list(Instance.objects.filter(compute__in=focus.members(cluster), is_template=False).select_related("compute").order_by("name")), cluster), {
            "site": cluster.datacenter, "customer": cluster.customer, "cluster": cluster.name}
        if group := request.GET.get("group", "")[:80]:
            vms, place = [vm for vm in vms if in_vm_group(vm.vm_group, group)], {**place, "group": group}
        scope = ""
    else:
        scope, hosts = request.GET.get("scope", ""), list(Compute.objects.prefetch_related("tags"))
        if scope.isdecimal() and (one := Cluster.objects.filter(pk=scope[:18]).first()):  # chosen on another page of Backups
            return redirect(reverse("protection") + "?" + urlencode({"site": one.datacenter, "customer": one.customer, "cluster": one.name}))
        if scope.startswith("group:") and (found := next((pair for value, pair in _groups() if value == scope), None)):
            return redirect(reverse("protection") + "?" + urlencode({"site": found[0].datacenter, "customer": found[0].customer, "cluster": found[0].name, "group": found[1]}))
        scope = scope if scope.startswith("org:") else ""
        vms, place = everywhere([host for host in hosts if not scope or host.customer == scope[4:]]), {"scope": scope} if scope else {}
        navigation["physical_query"] = urlencode(place)
    titles, show = _titles(), request.GET.get("show", "")
    lacking = {"gaps": [vm for vm in vms if vm.gaps], **{key: [vm for vm in vms if vm.cover[key][0] != GOOD] for key in titles}}
    show = show if show in SHOWN else ""
    labels = {"gaps": _("Look at these"), "backup": _("Without a good backup"), "snapshots": _("Without snapshots"), "redundancy": _("Not redundant"),
              "order": _("Without a number")}
    return render(request, "computes/cover.html", {
        **navigation, "cluster": cluster, "cluster_key": cluster.pk if cluster else 0, "tabs": backup_tabs(), "scope_fields": urlencode(place), "kinds": KINDS.items(), "show": show, "titles": titles.values(),
        "orgs": Cluster.objects.order_by("customer").values_list("customer", flat=True).distinct(), "selected_scope": scope, "clusters": Cluster.objects.order_by("customer", "datacenter", "name"),
        "groups": [(path, path) for _value, path in group_choices(cluster)] if cluster else [(value, f"{one.name} · {path}") for value, (one, path) in _groups()], "group": place.get("group", ""),
        "rows": [(vm, [(title, *vm.cover[key]) for key, title in titles.items()]) for vm in (lacking[show] if show else vms)],
        "choices": [("", _("All"), len(vms)), *((key, labels[key], len(found)) for key, found in lacking.items() if (found and (key == "gaps" or found != lacking["gaps"])) or key == show)]})


@never_cache
@superuser_only
@require_GET
def of_vm(request, pk):
    """The same of one VM, at the side of its page, each part with where it is set."""
    vm = get_object_or_404(Instance.objects.select_related("compute"), pk=pk)
    cluster = Cluster.of(vm.compute)
    if vm.is_template or cluster is None:
        raise Http404
    rows([vm], cluster)
    place = urlencode({"site": cluster.datacenter, "customer": cluster.customer, "cluster": cluster.name})

    def schedule(key, page, new, label):  # the one it has; of several, or none, where they are made
        found = vm.schedules[key]
        return [(reverse(page, args=[policy.pk]), policy.name, False) for policy in found] or [(reverse(new) + f"?vm={vm.pk}", label, False)]

    where = {"backup": schedule("backup", "vmbackups:policy", "vmbackups:policy_new", _("New backup schedule")),
             "snapshots": schedule("snapshots", "instances:snapshot_schedule", "instances:snapshot_schedule_new", _("New snapshot schedule")),
             "redundancy": [(reverse("instances:instance", args=[vm.pk]) + "#options", _("Settings of the VM"), True)],
             "order": [(reverse("availability") + f"?{place}#order", _("Start order"), True)] if vm.cover["order"][0] == GOOD else
                      [(reverse("cover_add", args=[cluster.pk, "order"]) + f"?vm={vm.pk}", _("Give it a number"), False)]}
    return render(request, "computes/cover_vm.html", {"vm": vm, "parts": [
        (title, *vm.cover[key][:3], vm.why.get(key, ([], []))[0], where[key] + [link for link in vm.why.get(key, ([], []))[1] if link[0] not in [one[0] for one in where[key]] and link[1] is not KINDS["backup"]])
        for key, title in _titles().items()],
                                                      "cluster_url": reverse("protection") + "?" + place})


KINDS = {"backup": gettext_lazy("Add to a backup schedule"), "snapshots": gettext_lazy("Add to a snapshot schedule"), "order": gettext_lazy("Give a start number")}


@never_cache
@superuser_only
@require_http_methods(["GET", "POST"])
def add(request, pk, kind):
    """Several VMs of the cluster added to a schedule that names its VMs, or to a new one, or to the start order: at the side of the page."""
    from power.views import append, follow_order
    from vmbackups.forms import check_hosts
    from vmbackups.models import BackupPolicy

    cluster = get_object_or_404(Cluster, pk=pk) if pk else None  # 0: of whatever clusters, from the page of an organization or of all
    if kind not in KINDS:
        raise Http404
    asked = [key for key in getattr(request, request.method).getlist("vm") if key.isdecimal() and len(key) <= 18]
    vms = list(Instance.objects.filter(pk__in=asked, is_template=False, **({"compute__in": focus.members(cluster)} if cluster else {})).select_related("compute").order_by("name"))
    if not vms:
        raise Http404
    back = redirect(reverse("protection") + ("?" + urlencode({"site": cluster.datacenter, "customer": cluster.customer, "cluster": cluster.name}) if cluster else ""))
    model, new = {"backup": (BackupPolicy, "vmbackups:policy_new"), "snapshots": (SnapshotPolicy, "instances:snapshot_schedule_new")}.get(kind, (None, ""))
    policies = [policy for policy in model.objects.order_by("name") if scope_of(policy) == "instances"] if model else []
    names, wrong = ", ".join(vm.name for vm in vms), ""
    if request.method == "POST" and kind == "order":
        with audit(request, None, "Start order", f"add {names}"[:800]), transaction.atomic():
            append(vms := [vm for vm in vms if not StartOrder.objects.filter(instance=vm).exists()])
        follow_order(request, vms, vms)
        messages.success(request, _("Saved."))
        return back
    if request.method == "POST":
        if request.POST.get("schedule") == "new":
            return redirect(reverse(new) + "?" + urlencode({"vm": [vm.pk for vm in vms]}, doseq=True))
        policy = next((policy for policy in policies if str(policy.pk) == request.POST.get("schedule")), None)
        try:
            if policy is None:
                raise ValidationError(_("Choose a schedule."))
            if kind == "backup":
                check_hosts(policy.target, {vm.compute for vm in vms})
        except ValidationError as error:
            wrong = " ".join(error.messages)
        else:
            with audit(request, None, f"{'Backup' if kind == 'backup' else 'Snapshot'} schedule {policy.name}", f"add {names}"[:800]), transaction.atomic():
                policy.instances.add(*vms)
                model.objects.filter(pk=policy.pk).update(owner=request.user)  # as who saves it: its jobs run as that administrator
            messages.success(request, _("Added to %(name)s.") % {"name": policy.name})
            return back
    return render(request, "computes/cover_add.html", {"kind": kind, "title": KINDS[kind], "vms": vms, "policies": policies, "wrong": wrong,
                                                       "twice": twice(model, [vm.pk for vm in vms]) if model else []})
