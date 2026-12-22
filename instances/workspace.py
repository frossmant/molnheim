from collections import defaultdict

from django import forms
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from accounts.models import VMRole
from admin.decorators import superuser_only
from computes.models import Compute
from operations.jobs import label_of
from operations.models import Operation, last_seen, worker_gone
from operations.utils import shown_label
from vrtManager.connection import wvmConnect
from .dashboard import latest
from .models import Instance


class RoleForm(forms.ModelForm):
    class Meta:
        model = VMRole
        fields = ["name", "parent", *VMRole.flags]
        labels = {"name": _("Name"), "parent": _("Inherit from"), "is_power": _("Power"),
                  "is_console": _("Console"), "is_change": _("Change"), "is_delete": _("Delete"),
                  "is_vnc": _("Console settings")}


@superuser_only
@require_http_methods(["GET", "POST"])
def roles(request):
    form = RoleForm(request.POST if request.method == "POST" else None)
    if request.method == "POST":
        if "remove" in request.POST:
            role = get_object_or_404(VMRole, pk=request.POST["remove"])
            if not role.vmrole_set.exists():
                role.delete()
            return redirect("vm_roles")
        if form.is_valid():
            form.save()
            return redirect("vm_roles")
    items = list(VMRole.objects.order_by("name"))
    for item in items:
        item.grants = [form.fields[k].label for k, v in item.effective().items() if v]
    return render(request, "vm_roles.html", {"form": form, "roles": items})


@login_required
@never_cache
@require_GET
def activity(request):
    user = request.user
    ops = Operation.visible_to(user)
    active = ops.filter(state__in=Operation.ACTIVE)
    errors = ops.filter(state__in=(Operation.FAILED, Operation.UNCERTAIN), resolution="")
    alarms = []
    if user.has_perm("accounts.monitor_hosts"):
        for host in latest():
            if not host.fresh or not host.sample.online:
                alarms.append((host.name, _("No recent data") if not host.fresh else _("Unreachable")))
            else:
                alarms.extend((host.name, warning) for warning in host.sample.warnings)
    if active.exclude(worker=Operation.REQUEST).exists() and worker_gone(last_seen()):
        alarms.append((_("Jobs"), _("Worker unavailable")))
    rows = list(active.order_by("created_at")) + list(errors.order_by("-created_at")[:8])
    for op in rows:
        op.display = shown_label(op, user)
        op.action = label_of(op.kind)
    return render(request, "activity.html", {"rows": rows, "running": active.count(),
                  "alarms": alarms, "count": len(alarms) + errors.count()})


@login_required
@never_cache
@require_GET
def inventory(request):
    user = request.user
    vms = Instance.objects.order_by("name")
    if not user.is_superuser:
        if not user.has_perm("instances.view_instances"):
            vms = vms.filter(userinstance__user=user)
        return render(request, "inventory.html", {"owned": vms})
    sites = defaultdict(list)
    by_host = defaultdict(list)
    for vm in vms:
        by_host[vm.compute_id].append(vm)
    for host in Compute.objects.order_by("name").prefetch_related("tags"):
        host.guests = by_host[host.pk]
        site = next((t.name[3:] for t in host.tags.all() if t.name.startswith("dc-") and t.name[3:]), _("Default"))
        sites[site].append(host)
    return render(request, "inventory.html", {"sites": sorted(sites.items())})


@superuser_only
@never_cache
@require_GET
def resources(request, pk):
    host = get_object_or_404(Compute, pk=pk)
    try:
        conn = wvmConnect(host.hostname, host.login, host.password, host.type)
        networks = sorted(conn.get_networks())
        pools = sorted(conn.get_storages())
    except Exception:
        return render(request, "resources.html", {"offline": True})
    return render(request, "resources.html", {"host": host, "networks": networks, "pools": pools})
