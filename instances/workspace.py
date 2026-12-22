from collections import defaultdict
from hashlib import sha256

from django import forms
from django.db import transaction
from django.http import Http404
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from accounts.models import VMRole
from admin.decorators import superuser_only
from computes import inventory as fleet_tree
from computes.cluster import groups as cluster_groups
from computes.models import Cluster, Compute, Datacenter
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
    finished = list(ops.filter(state__in=Operation.TERMINAL, finished_at__isnull=False).order_by("-finished_at")[:20])
    for op in rows + finished:
        op.display = shown_label(op, user)
        op.action = label_of(op.kind)
    return render(request, "activity.html", {"rows": rows, "finished": finished, "running": active.count(),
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
    def branch(name, icon):
        return {"name": name, "icon": icon, "children": {}, "hosts": []}

    hosts = list(Compute.objects.order_by("name").prefetch_related("tags"))
    sites = {name: branch(name, "bi-buildings") for name in Datacenter.names(hosts)}
    by_host = defaultdict(list)
    for vm in vms:
        by_host[vm.compute_id].append(vm)
    for host in hosts:
        host.guests = by_host[host.pk]
        node = sites[host.site_name]
        for icon, name in (("bi-people", host.customer), ("bi-diagram-3", host.cluster)):
            if name:
                node = node["children"].setdefault((icon, name), branch(name, icon))
        node["hosts"].append(host)

    def ordered(nodes):
        for node in nodes.values():
            node["children"] = ordered(node["children"])
        return sorted(nodes.values(), key=lambda node: node["name"])

    return render(request, "inventory.html", {"sites": ordered(sites)})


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


class PlacementForm(forms.Form):
    hosts = forms.ModelMultipleChoiceField(queryset=Compute.objects.all(), label=_("Hosts"),
                                           widget=forms.CheckboxSelectMultiple)
    datacenter = forms.CharField(max_length=80, label=_("Datacenter"))
    customer = forms.CharField(max_length=80, required=False, label=_("Customer"))
    cluster = forms.CharField(max_length=80, required=False, label=_("Cluster"))


@superuser_only
@require_http_methods(["GET", "POST"])
@transaction.atomic
def placement(request):
    selected = None
    if request.GET.get("manage"):
        if not request.GET["manage"].isascii() or not request.GET["manage"].isdigit() or len(request.GET["manage"]) > 18:
            raise Http404
        selected = get_object_or_404(Cluster.objects.select_for_update(), pk=request.GET["manage"])
    hosts = list(Compute.objects.prefetch_related("tags").order_by("name"))
    initial = {"datacenter": request.GET.get("site", "Default"), "customer": request.GET.get("customer", ""),
               "cluster": request.GET.get("cluster", ""), "hosts": request.GET.getlist("node")}
    for host in hosts:
        if str(host.pk) == request.GET.get("edit"):
            initial = dict(hosts=[host.pk], datacenter=host.site_name, customer=host.customer, cluster=host.cluster)
    revision = ""
    if selected:
        # A stale form must not silently evict hosts added by another administrator.
        placements = [(h.pk, h.site_name, h.customer, h.cluster) for h in hosts]
        revision = sha256(repr((selected.datacenter, selected.customer, selected.name, placements)).encode()).hexdigest()
        initial = dict(datacenter=selected.datacenter, customer=selected.customer, cluster=selected.name,
                       hosts=[h.pk for h in hosts if selected.contains(h)])
    form = PlacementForm(request.POST if request.method == "POST" else None, initial=initial)
    creating = "new_cluster" in request.POST
    if selected or creating or "new_site" in request.POST:
        form.fields["hosts"].required = False
    if selected or creating:
        form.fields["cluster"].required = True
    if selected and request.method == "POST" and request.POST.get("revision") != revision:
        return render(request, "placement_conflict.html", status=409)
    if form.is_valid():
        values = form.cleaned_data.copy()
        members = values.pop("hosts")
        key = dict(datacenter=values["datacenter"], customer=values["customer"], name=values["cluster"])
        duplicates = Cluster.objects.filter(**key)
        if selected:
            duplicates = duplicates.exclude(pk=selected.pk)
        if (selected or creating) and duplicates.exists():
            form.add_error("cluster", _("This cluster already exists."))
        else:
            Datacenter.objects.get_or_create(name=values["datacenter"])
            if selected:
                old = [host.pk for host in hosts if selected.contains(host)]
                Compute.objects.filter(pk__in=old).exclude(pk__in=members).update(cluster="")
                Cluster.objects.filter(pk=selected.pk).update(**key)
            elif "new_site" in request.POST:
                return redirect("placement")
            elif values["cluster"]:
                Cluster.objects.get_or_create(**key)
            members.update(**values)
            return redirect("placement")
    fields = []
    for key in ("datacenter", "customer", "cluster"):
        form.fields[key].widget.attrs.update({"list": key, "class": "form-control"})
        names = Datacenter.names(hosts) if key == "datacenter" else sorted({getattr(h, key) for h in hosts} - {""})
        fields.append((form[key], names))
    return render(request, "placement.html", {**fleet_tree.tree(request, hosts),
        "hosts": hosts if selected else fleet_tree.scoped(request, hosts), "form": form, "fields": fields,
        "revision": revision, "managed": Cluster.objects.all(), "selected": selected, "clusters": cluster_groups(fleet_tree.scoped(request, hosts))})
