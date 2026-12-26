"""What each VM is protected by, side by side: backups, snapshots, its redundancy group, its place in the start order and its power saving group. A page of a
cluster and one of a VM; each part is set where it always was, and is only told of here."""
from django.http import Http404
from django.shortcuts import render
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from admin.decorators import superuser_only
from instances.models import Instance, SnapshotPolicy

from . import availability, focus, powersave
from .failover import group_of
from .models import Cluster

GOOD, LOOK, BAD, NONE = "good", "look", "bad", "none"
SHOWN = ("gaps", "backup", "snapshots", "redundancy", "order", "power")


def _schedules(model, wanted):
    """{VM: the names of the schedules in use that are for it}."""
    found = {}
    for policy in model.objects.filter(enabled=True).order_by("name"):
        for pk in policy.vms().filter(pk__in=wanted).values_list("pk", flat=True):
            found.setdefault(pk, []).append(policy)
    return found


def _backup(row, policies, anywhere):
    from molnheim.common_tags import when

    names = ", ".join(policy.name for policy in policies)
    if row.point is None:
        if not anywhere:
            return NONE, _("Not set up"), _("Nothing is backed up yet: there is no backup target.")
        return (LOOK, _("None yet"), names) if policies else (BAD, _("None"), _("No schedule backs it up."))
    taken = when(row.point.created_at)
    if row.overdue:
        return LOOK, _("Overdue"), format_html("{} {}{}", _("Last one:"), taken, f" · {names}" if names else "")
    return (GOOD, taken, names) if policies else (LOOK, taken, _("No schedule: the next one is by hand."))


def rows(vms, cluster):
    """The VMs, all of the cluster, with cover: {backup, snapshots, redundancy, order, power}, each (state, what it is in a word or two, more of it)."""
    from power.models import StartOrder
    from vmbackups.models import BackupPolicy, BackupTarget
    from vmbackups.utils import pending_deletes
    from vmbackups.views import protection

    keys, anywhere = [vm.pk for vm in vms], BackupTarget.objects.exists()
    backups, snapshots = _schedules(BackupPolicy, keys), _schedules(SnapshotPolicy, keys)
    by_key = {vm.pk: vm for vm in vms}
    latest = {row.vm.pk: row for row in protection(members=keys, schedules=[(policy, by_key[pk]) for pk, found in backups.items() for policy in found],
                                                   deleting=pending_deletes())["coverage"]}
    standing = availability.standing(vms)
    order = {row.instance_id: row for row in StartOrder.objects.filter(instance__in=keys)}
    groups = {group.pk: group for group in powersave.groups_of(cluster)}
    homes = {host.pk: group["name"] for host in {vm.compute for vm in vms} if (group := group_of(cluster, host.pk))}
    for vm in vms:
        stands, place, quiet = standing.get(vm.pk), order.get(vm.pk), groups.get(vm.power_group_id)
        home = homes.get(vm.compute_id, "")
        redundant = {availability.READY: (GOOD, home), availability.LOOK: (LOOK, _("It would not start on another host now.")),
                     availability.STAYS: (NONE, "")}.get(stands, (NONE, "" if home else _("Its host is in no redundancy group.")))
        vm.cover = {
            "backup": _backup(latest[vm.pk], backups.get(vm.pk, []), anywhere),
            "snapshots": (GOOD, _("Scheduled"), ", ".join(policy.name for policy in snapshots[vm.pk])) if vm.pk in snapshots else (NONE, _("None"), ""),
            "redundancy": (redundant[0], availability.called(stands or availability.OFF), redundant[1]),
            "order": (GOOD, _("Number %(number)s") % {"number": place.place}, "") if place else (NONE, _("No number"), _("It is not started by the panel when its host has restarted.")),
            "power": (GOOD, quiet.name, f"{quiet.starts}–{quiet.ends}" if quiet.enabled else _("The group is off")) if quiet else (NONE, _("Always on"), ""),
        }
        vm.gaps = [key for key, part in vm.cover.items() if part[0] in (LOOK, BAD)]
    return vms


def _titles():
    return {"backup": _("Backups"), "snapshots": _("Snapshots"), "redundancy": _("Redundancy"), "order": _("Start order"), "power": _("Power saving")}


@never_cache
@superuser_only
@require_GET
def page(request):
    navigation, cluster = availability._cluster(request)
    vms = rows(list(Instance.objects.filter(compute__in=focus.members(cluster), is_template=False).select_related("compute").order_by("name")), cluster)
    titles, show = _titles(), request.GET.get("show", "")
    lacking = {"gaps": [vm for vm in vms if vm.gaps], **{key: [vm for vm in vms if vm.cover[key][0] != GOOD] for key in titles}}
    show = show if show in SHOWN else ""
    labels = {"gaps": _("Look at these"), "backup": _("Without a good backup"), "snapshots": _("Without snapshots"), "redundancy": _("Not redundant"),
              "order": _("Without a number"), "power": _("Always on")}
    return render(request, "computes/cover.html", {
        **navigation, "cluster": cluster, "all": len(vms), "show": show, "titles": titles.values(),
        "rows": [(vm, [(title, *vm.cover[key]) for key, title in titles.items()]) for vm in (lacking[show] if show else vms)],
        "choices": [("", _("All"), len(vms)), *((key, labels[key], len(found)) for key, found in lacking.items() if found or key == show)]})


@never_cache
@superuser_only
@require_GET
def of_vm(request, pk):
    """The same of one VM, at the side of its page, each part with where it is set."""
    from django.shortcuts import get_object_or_404

    vm = get_object_or_404(Instance.objects.select_related("compute"), pk=pk)
    cluster = Cluster.of(vm.compute)
    if vm.is_template or cluster is None:
        raise Http404
    rows([vm], cluster)
    place = powersave.address(cluster).partition("?")[2]
    where = {"backup": (reverse("vmbackups:policies"), _("Backup schedules")), "snapshots": (reverse("instances:snapshot_schedules"), _("Snapshot schedules")),
             "redundancy": (reverse("instances:instance", args=[vm.pk]) + "#options", _("Settings of the VM")),
             "order": (reverse("availability") + f"?{place}#order", _("Start order")), "power": (powersave.address(cluster), _("Power saving groups"))}
    return render(request, "computes/cover_vm.html", {"vm": vm, "parts": [(title, *vm.cover[key], *where[key]) for key, title in _titles().items()],
                                                      "cluster_url": reverse("protection") + "?" + place})
