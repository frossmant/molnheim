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
from computes.models import Cluster, Compute, Datacenter, Organization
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
    datacenter = forms.CharField(max_length=80, label=_("Site"))
    customer = forms.CharField(max_length=80, required=False, label=_("Organization"))
    cluster = forms.CharField(max_length=80, required=False, label=_("Cluster"))


def rename_branch(hosts, site, org, name):
    """Update the saved inventory and host placement together, including legacy dc- tags."""
    sites = set(Datacenter.names(hosts))
    if site not in sites:
        raise Http404
    members = [host for host in hosts if host.site_name == site]
    clusters = Cluster.objects.filter(datacenter=site)
    organizations = Organization.objects.filter(site=site)
    if org:
        names = {host.customer for host in members} | set(clusters.values_list("customer", flat=True))
        names.update(organizations.values_list("name", flat=True))
        if org not in names:
            raise Http404
        if name in names:
            return False
        organizations.filter(name=org).delete()
        Organization.objects.create(site=site, name=name)
        clusters.filter(customer=org).update(customer=name)
        Compute.objects.filter(pk__in=[h.pk for h in members if h.customer == org]).update(customer=name)
    else:
        if name in sites or Cluster.objects.filter(datacenter=name).exists() or Organization.objects.filter(site=name).exists():
            return False
        Datacenter.objects.get_or_create(name=name)
        organizations.update(site=name)
        clusters.update(datacenter=name)
        Compute.objects.filter(pk__in=[h.pk for h in members]).update(datacenter=name)
        Datacenter.objects.filter(name=site).delete()
    return True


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
    rename = None
    if not selected and request.GET.get("site") and "cluster" not in request.GET:
        site, org = request.GET["site"], request.GET.get("customer", "")
        rename = forms.Form(request.POST if "rename" in request.POST else None)
        rename.fields["name"] = forms.CharField(max_length=80, initial=org or site,
            label=_("Organization") if org else _("Site"), widget=forms.TextInput(attrs={"class": "form-control"}))
        if rename.is_valid():
            if rename_branch(hosts, site, org, rename.cleaned_data["name"]):
                return redirect("placement")
            rename.add_error("name", _("This name is already in use."))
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
    form = PlacementForm(request.POST if request.method == "POST" and "rename" not in request.POST else None, initial=initial)
    creating = "new_cluster" in request.POST
    new_org = "new_org" in request.POST
    if new_org:
        form.fields["customer"].required = True
    if selected or creating or new_org or "new_site" in request.POST:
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
            if values["customer"] and "new_site" not in request.POST:
                Organization.objects.get_or_create(site=values["datacenter"], name=values["customer"])
            if selected:
                old = [host.pk for host in hosts if selected.contains(host)]
                Compute.objects.filter(pk__in=old).exclude(pk__in=members).update(cluster="")
                Cluster.objects.filter(pk=selected.pk).update(**key)
            elif new_org or "new_site" in request.POST:
                return redirect("placement")
            elif values["cluster"]:
                Cluster.objects.get_or_create(**key)
            members.update(**values)
            return redirect("placement")
    fields = []
    for key in ("datacenter", "customer", "cluster"):
        form.fields[key].widget.attrs.update({"list": key, "class": "form-control"})
        names = Datacenter.names(hosts) if key == "datacenter" else sorted({getattr(h, key) for h in hosts} - {""})
        if key == "customer":
            names = sorted(set(names).union(Organization.objects.values_list("name", flat=True)))
        if key == "cluster":
            names = sorted(set(names).union(Cluster.objects.values_list("name", flat=True)))
        fields.append((form[key], names))
    return render(request, "placement.html", {**fleet_tree.tree(request, hosts),
        "hosts": hosts, "rename": rename, "form": form, "fields": fields,
        "revision": revision, "managed": Cluster.objects.all(), "selected": selected})


@superuser_only
@require_http_methods(["POST"])
def vm_group(request, pk):
    vm = get_object_or_404(Instance, pk=pk, is_template=False)
    name = request.POST.get("vm_group")
    if name is None or len(name) > 80 or not name.isprintable():
        from django.http import HttpResponseBadRequest
        return HttpResponseBadRequest()
    vm.vm_group = name.strip()
    vm.save(update_fields=["vm_group"])
    return redirect("instances:instance", pk=vm.pk)
