"""The dashboard of a user who does not see the hosts: their VMs with what they may do at once, and what is left of their quotas. Both are asked for by
the page after it is shown, as the hosts take their time to answer."""
from django.http import Http404
from django.shortcuts import render
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from accounts.models import GroupQuota, UserAttributes, UserInstance
from accounts.rights import create_places, group_vms, may_somewhere, visible_vms, vm_rights
from computes.models import Compute
from vmbackups.models import last_backups

from . import utils

SHOWN = 12


def limited(user):
    """[(name of the group or "", its limits, a function that gives its VMs)] of the quotas that hold for the user and have a limit, if there is anything
    the user could add to."""
    if user.is_superuser or not (may_somewhere(user, "change") or may_somewhere(user, "clone") or create_places(user)):
        return []
    own = UserAttributes.objects.filter(user=user).first()
    found = [("", own, lambda: [row.instance for row in UserInstance.objects.filter(user=user, instance__is_template=False).select_related("instance__compute")])] if own else []
    found += [(quota.group.name, quota, lambda group=quota.group: group_vms(group)) for quota in GroupQuota.objects.filter(group__user=user).select_related("group__inventory")]
    return [row for row in found if any(getattr(row[1], name) >= 0 for name in ("max_instances", "max_cpus", "max_memory", "max_disk_size"))]


def quotas(user):
    """[{group, rows: [{name, used, limit, percent}]}]; used is None when a host cannot tell."""
    shown = []
    for group, limits, members in limited(user):
        used = utils.quota_used(members(), sized=max(limits.max_cpus, limits.max_memory, limits.max_disk_size) >= 0)
        rows = []
        for name, limit, has, unit in ((_("Virtual machines"), limits.max_instances, used[0], ""), (_("vCPUs"), limits.max_cpus, used[1], ""),
                                       (_("Memory"), limits.max_memory, used[2], "MiB"), (_("Disk"), limits.max_disk_size, used[3], "GiB")):
            if limit >= 0:
                if unit == "MiB":
                    unit, limit, has = "GiB", round(limit / 1024, 1), None if has is None else round(has / 1024, 1)
                rows.append({"name": name, "used": has, "limit": limit, "unit": unit,
                             "percent": None if has is None else 100 if has >= limit else round(100 * has / limit)})
        shown.append({"group": group, "rows": rows})
    return shown


@never_cache
@require_GET
def mine(request, part):
    if part == "limits":
        return render(request, "instances/my_limits.html", {"quotas": quotas(request.user)})
    if part != "vms":
        raise Http404
    vms = list(visible_vms(request.user).filter(is_template=False).select_related("compute").order_by("name")[:SHOWN + 1])
    more, vms = len(vms) > SHOWN, vms[:SHOWN]
    states = utils.vm_states(request.user, Compute.objects.filter(pk__in={vm.compute_id for vm in vms}))
    rights = {vm.pk: vm_rights(request.user, vm) or () for vm in vms}
    backups = last_backups([vm.uuid for vm in vms if "details" in rights[vm.pk]])
    for vm in vms:
        vm.state = states[str(vm.compute_id)].get("vms", {}).get(vm.uuid, (None, None))[1]
        vm.console = "console" in rights[vm.pk] and not vm.compute.read_only
        vm.details, vm.backed_up = "details" in rights[vm.pk], backups.get(vm.uuid)
    return render(request, "instances/my_vms.html", {"vms": vms, "more": more})
