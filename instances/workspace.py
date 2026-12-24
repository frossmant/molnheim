from collections import defaultdict
from hashlib import sha256

from django import forms
from django.db import transaction
from django.db.models import Value
from django.db.models.functions import Concat
from django.http import Http404
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.text import capfirst
from django.utils.translation import gettext_lazy as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from accounts.models import GroupInventory
from accounts.rights import visible_vms
from admin.decorators import superuser_only
from computes import inventory as fleet_tree
from computes.models import Cluster, Compute, Datacenter, Organization
from logs.audit import audit, audit_vm
from operations.jobs import action_of
from operations.models import Operation, last_seen, worker_gone
from operations.utils import shown_label
from vrtManager.connection import wvmConnect
from .dashboard import latest
from .models import HostAlarm, Instance


# how a change made in Molnheim is told in the corner once it is done; the log keeps the action's own words
DONE = {
    "add": _("Added"), "create": _("Created"), "change": _("Saved"), "delete": _("Deleted"), "start": _("Started"), "stop": _("Stopped"),
    "change XML": _("Saved"), "autostart on": _("Autostart turned on"), "autostart off": _("Autostart turned off"),
    "maintenance on": _("Put in maintenance"), "maintenance off": _("Taken out of maintenance"), "turn on": _("Turned on"), "turn off": _("Turned off"),
    "block": _("Blocked"), "unblock": _("Unblocked"), "acknowledge": _("Acknowledged"), "resolve": _("Resolved"),
    "set password": _("Password changed"), "change password": _("Password changed"),
    "hide the setup checklist": _("The setup checklist is hidden"), "show the setup checklist": _("The setup checklist is shown"),
}


def said(op):
    action = op.action
    if op.kind == "panel.change" and op.state == Operation.SUCCEEDED:
        return DONE.get(op.result.get("action", ""), capfirst(action))
    return capfirst(action)


@login_required
@never_cache
@require_GET
def activity(request):
    user = request.user
    ops = Operation.visible_to(user)
    active = ops.filter(state__in=Operation.ACTIVE)
    errors = ops.filter(state=Operation.UNCERTAIN, resolution="")
    alarms = []
    if user.has_perm("accounts.monitor_hosts"):
        # what the Needs attention page has of the hosts: one that is acknowledged is no longer told of
        alarms = [(f"alarm-{alarm.pk}", alarm.compute.name, _("Unreachable") if alarm.category == "offline" else alarm.detail)
                  for alarm in HostAlarm.objects.filter(resolved_at=None, acknowledged_at=None).select_related("compute").order_by("-opened_at")]
        alarms += [(f"alarm-stale-{host.pk}", host.name, _("No recent data")) for host in latest() if not host.fresh]
    if active.exclude(worker=Operation.REQUEST).exists() and worker_gone(last_seen()):
        alarms.append(("alarm-worker", _("Jobs"), _("Worker unavailable")))
    failures = list(errors.order_by("-created_at")[:20])
    recent = Operation.objects.filter(state__in=Operation.TERMINAL, finished_at__isnull=False).order_by("-finished_at", "-pk")
    shared = []
    if not user.is_superuser:
        # A shared VM permits a status notice only. Job detail permissions stay unchanged.
        vms = visible_vms(user)
        keys = vms.exclude(uuid="").annotate(key=Concat(Value("instance:"), "uuid")).values("key")
        others = recent.exclude(user=user).filter(resource__in=keys).values("pk", "state", "resource")[:100]
        shared = list(others)
        if shared:
            names = {"instance:" + uuid: name for uuid, name in vms.filter(
                uuid__in=[item["resource"].partition(":")[2] for item in shared]).values_list("uuid", "name")}
            for item in shared:
                item["name"] = names.get(item["resource"])
        recent = recent.filter(user=user)
    finished = list(recent.exclude(kind="panel.maintenance", state=Operation.SUCCEEDED)[:100])
    running = list(active.order_by("created_at")[:10])
    for op in finished + failures + running:
        op.display = shown_label(op, user)
        op.action = _(action_of(op))
    for op in finished:
        op.said = said(op)
        op.by = "" if op.user_id == user.pk else op.username
        op.here = op.kind == "panel.change" and op.user_id == user.pk  # the page it was done on says it too
    return render(request, "activity.html", {"finished": finished, "shared": shared, "active_jobs": running, "failures": failures, "running": active.count(),
                  "failed": ops.filter(state=Operation.FAILED, resolution="").count(),
                  "alarms": alarms, "count": len(alarms) + errors.count()})


@login_required
@never_cache
@require_GET
def inventory(request):
    user = request.user
    vms = Instance.objects.order_by("name")
    if not user.is_superuser:
        vms = visible_vms(user, vms)
        if "palette" in request.GET:
            return render(request, "palette_items.html", {"vms": vms.select_related("compute").prefetch_related("userinstance_set")})
        return render(request, "inventory.html", {"owned": vms})
    if "palette" in request.GET:
        return render(request, "palette_items.html", {
            "vms": vms.select_related("compute").prefetch_related("tags", "compute__tags"),
            "hosts": Compute.objects.prefetch_related("tags").order_by("name"),
            "clusters": Cluster.objects.all(),
        })

    def branch(name, icon):
        return {"name": name, "icon": icon, "children": {}, "hosts": []}

    hosts = list(Compute.objects.order_by("name").prefetch_related("tags"))
    organizations = {}

    def folder(customer, site, cluster=""):
        name = customer or "Default"
        node = organizations.setdefault(customer, branch(name, "bi-people"))
        for icon, label in (("bi-buildings", site), ("bi-diagram-3", cluster)):
            if label:
                node = node["children"].setdefault(label, branch(label, icon))
        return node

    clusters = list(Cluster.objects.all())
    for org, site in fleet_tree.branches(hosts, clusters):
        folder(org, site)
    for cluster in clusters:
        folder(cluster.customer, cluster.datacenter, cluster.name)
    by_host = defaultdict(list)
    for vm in vms:
        by_host[vm.compute_id].append(vm)
    for host in hosts:
        host.guests = by_host[host.pk]
        node = folder(host.customer, host.site_name, host.cluster)
        node["hosts"].append(host)

    def ordered(nodes):
        for node in nodes.values():
            node["children"] = ordered(node["children"])
        return sorted(nodes.values(), key=lambda node: node["name"])

    return render(request, "inventory.html", {"sites": ordered(organizations)})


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
    customer = forms.CharField(max_length=80, required=False, label=_("Organization"))
    datacenter = forms.CharField(max_length=80, label=_("Site"))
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
        organizations.filter(name=org).update(name=name)
        Organization.objects.get_or_create(site=site, name=name)
        clusters.filter(customer=org).update(customer=name)
        Compute.objects.filter(pk__in=[h.pk for h in members if h.customer == org]).update(customer=name)
        GroupInventory.rename_sites(lambda o, s: (name, s) if (o, s) == (org, site) else (o, s))
    else:
        if name in sites or Cluster.objects.filter(datacenter=name).exists() or Organization.objects.filter(site=name).exists():
            return False
        Datacenter.objects.get_or_create(name=name)
        organizations.update(site=name)
        clusters.update(datacenter=name)
        Compute.objects.filter(pk__in=[h.pk for h in members]).update(datacenter=name)
        GroupInventory.rename_sites(lambda o, s: (o, name) if s == site else (o, s))
        Datacenter.objects.filter(name=site).delete()
    return True


def create_branch(request, hosts, kind):
    """Only the new name is editable. Resolve its parent from the inventory."""
    from django.urls import reverse
    from urllib.parse import urlencode

    org, site = request.GET.get("customer", ""), request.GET.get("site", "")
    titles = {"organization": _("Create organization"), "site": _("Create site"), "cluster": _("Create cluster")}
    form = forms.Form(request.POST if request.method == "POST" else None)
    form.fields["name"] = forms.CharField(max_length=80, label=_("Name"),
        widget=forms.TextInput(attrs={"class": "form-control", "autofocus": True}))
    orgs = Organization.objects
    clusters = Cluster.objects
    pairs = fleet_tree.branches(hosts, clusters.all())
    names = {customer for customer, _site in pairs}
    parents = []
    if kind != "organization":
        if org not in names:
            raise Http404
        parents.append(org or "Default")
    if kind == "cluster":
        if not site or (org, site) not in pairs:
            raise Http404
        parents.append(site)
    if form.is_valid():
        name = form.cleaned_data["name"]
        if kind == "organization":
            duplicate = name == "Default" or name in names
            path = dict(customer=name)
        elif kind == "site":
            duplicate = (org, name) in pairs
            path = dict(site=name, customer=org)
        else:
            duplicate = clusters.filter(customer=org, datacenter=site, name=name).exists()
            path = dict(site=site, customer=org, cluster=name)
        if duplicate:
            form.add_error("name", _("This name is already in use."))
        else:
            with audit(request, None, "Inventory", f"create {kind} {' / '.join([*parents, name])}"):
                if kind == "organization":
                    orgs.get_or_create(name=name, site="")
                elif kind == "site":
                    Datacenter.objects.get_or_create(name=name)
                    orgs.get_or_create(name=org, site=name)
                else:
                    clusters.get_or_create(customer=org, datacenter=site, name=name)
            return redirect(reverse("computes") + "?" + urlencode(path))
    return render(request, "placement.html", {**fleet_tree.tree(request, hosts), "branch_form": form,
                  "branch_title": titles[kind], "parent_path": " / ".join(parents)})


def edit_inventory(request, selected, hosts):
    from django.contrib import messages
    from django.urls import reverse
    from urllib.parse import urlencode

    q = request.GET
    kind = q["change"]
    name = request.POST.get("name", "").strip()
    if kind not in ("remove", "move_group", "default", "move_cluster", "delete_organization", "delete_cluster") and (not name or len(name) > 80 or not name.isprintable() or " / " in name):
        raise ValueError(_("Choose a valid name of up to 80 characters."))
    duplicate = _("This name is already in use.")
    clusters = Cluster.objects
    orgs = Organization.objects
    org, site = q.get("customer", ""), q.get("site", "")
    pairs = fleet_tree.branches(hosts, clusters.all())
    if kind == "delete_organization":
        if "customer" not in q or not any(o == org for o, _ in pairs):
            raise Http404
        owned = clusters.filter(customer=org)
        if owned.filter(is_default=True).exists():
            raise ValueError(_("Choose a default cluster in another organization first."))
        if any(h.customer == org for h in hosts):
            raise ValueError(_("Move all hosts and virtual machines out of this organization first."))
        with audit(request, None, f"Organization {org or 'Default'}", "delete organization"):
            owned.delete()
            orgs.filter(name=org).delete()
            GroupInventory.rename_sites(lambda o, s: None if o == org else (o, s))
            orphaned = {s for o, s in pairs if o == org} - {s for o, s in pairs if o != org}
            Datacenter.objects.filter(name__in=orphaned).delete()
        return redirect(reverse("computes") + "?inventory=1")
    if kind == "organization":
        if not any(o == org for o, _ in pairs):
            raise Http404
        if name == "Default":
            name = ""
        if any(o == name for o, _ in pairs):
            raise ValueError(duplicate)
        with audit(request, None, f"Organization {org or 'Default'}", f"rename to {name}"):
            orgs.filter(name=org).update(name=name)
            clusters.filter(customer=org).update(customer=name)
            Compute.objects.filter(customer=org).update(customer=name)
            GroupInventory.rename_sites(lambda o, s: (name, s) if o == org else (o, s))
        path = dict(customer=name)
    elif kind == "site":
        if not site or (org, site) not in pairs:
            raise Http404
        if (org, name) in pairs:
            raise ValueError(duplicate)
        ids = [h.pk for h in hosts if h.customer == org and h.site_name == site]
        with audit(request, None, f"Site {org}/{site}", f"rename to {name}"):
            Datacenter.objects.get_or_create(name=name)
            orgs.filter(name=org, site=site).update(site=name)
            orgs.get_or_create(name=org, site=name)
            clusters.filter(customer=org, datacenter=site).update(datacenter=name)
            Compute.objects.filter(pk__in=ids).update(datacenter=name)
            GroupInventory.rename_sites(lambda o, s: (o, name) if (o, s) == (org, site) else (o, s))
            if not any(o != org and s == site for o, s in pairs):
                Datacenter.objects.filter(name=site).delete()
        path = dict(customer=org, site=name)
    elif selected:
        ids = [h.pk for h in hosts if selected.contains(h)]
        path = dict(customer=selected.customer, site=selected.datacenter, cluster=selected.name)
        if kind == "delete_cluster":
            if selected.is_default or ids:
                raise ValueError(_("Only an empty, non-default cluster can be deleted."))
            with audit(request, None, f"Cluster {selected}", "delete cluster"):
                orgs.get_or_create(name=selected.customer, site=selected.datacenter)
                selected.delete()
                path.pop("cluster")
        elif kind == "default":
            with audit(request, None, f"Cluster {selected}", "set default cluster"):
                clusters.filter(is_default=True).update(is_default=None)
                selected.is_default = True
                selected.save(update_fields=["is_default"])
        elif kind == "move_cluster":
            from urllib.parse import parse_qs

            target = parse_qs(request.POST.get("destination", ""), keep_blank_values=True)
            customer = target.get("customer", [None])[0]
            destination = target.get("site", [None])[0]
            if not destination or (customer, destination) not in pairs:
                raise Http404
            if clusters.filter(customer=customer, datacenter=destination, name=selected.name).exists():
                raise ValueError(duplicate)
            with audit(request, None, f"Cluster {selected}", f"move cluster to {customer or 'Default'} / {destination}"):
                orgs.get_or_create(name=selected.customer, site=selected.datacenter)
                selected.customer, selected.datacenter = customer, destination
                selected.save(update_fields=["customer", "datacenter"])
                Compute.objects.filter(pk__in=ids).update(customer=customer, datacenter=destination)
                path.update(customer=customer, site=destination)
        elif kind == "cluster":
            if selected.name != q.get("old"):
                raise Http404
            if clusters.filter(customer=selected.customer, datacenter=selected.datacenter, name=name).exists():
                raise ValueError(duplicate)
            with audit(request, None, f"Cluster {selected}", f"rename to {name}"):
                selected.name = name
                selected.save(update_fields=["name"])
                Compute.objects.filter(pk__in=ids).update(cluster=name)
            path["cluster"] = name
        elif kind in ("group", "remove", "move_group"):
            old = q.get("old", "")
            if kind == "move_group":
                if request.POST.get("cluster_id") != str(selected.pk) or "vm_group" not in request.POST:
                    raise Http404
                old = request.POST.get("previous_group", "")
            guests = list(Instance.objects.select_for_update().filter(compute_id__in=ids, is_template=False).exclude(vm_group=""))
            known = set(selected.vm_groups) | {vm.vm_group for vm in guests}

            def under(item, root):
                return item == root or item.startswith(root + " / ")

            if not old or not any(under(g, old) for g in known):
                raise Http404
            affected = [vm for vm in guests if under(vm.vm_group, old)]
            pending = Operation.objects.filter(kind="instance.create", state__in=Operation.ACTIVE)
            if any(str(job.get("cluster_id")) == str(selected.pk) and under(job.get("vm_group", ""), old)
                   for job in pending.values_list("params", flat=True)):
                raise ValueError(_("Wait for VM creation in this group to finish."))
            remaining = [g for g in selected.vm_groups if not under(g, old)]
            new = ""
            if kind == "remove":
                if affected:
                    raise ValueError(_("Move all VMs out of this group and its subgroups first."))
                action = f"remove group {old}"
            else:
                parent, sep, leaf = old.rpartition(" / ")
                if kind == "move_group":
                    destination = request.POST["vm_group"]
                    if destination and not any(under(g, destination) for g in known):
                        raise Http404
                    if under(destination, old):
                        raise ValueError(_("A group cannot move into itself or a subgroup."))
                    new = destination + " / " + leaf if destination else leaf
                    if parent and parent not in remaining:
                        remaining.append(parent)
                else:
                    new = parent + sep + name
                if any(under(g, new) for g in known):
                    raise ValueError(duplicate)
                if any(len(new + g[len(old):]) > 80 for g in known if under(g, old)):
                    raise ValueError(_("A nested group path exceeds 80 characters."))
                remaining.extend(new + g[len(old):] for g in selected.vm_groups if under(g, old))
                verb = "move" if kind == "move_group" else "rename"
                action = f"{verb} group {old} → {new}"
                path["group"] = new
            with audit(request, None, f"Cluster {selected}", action):
                for vm in affected:
                    set_group(request, vm, new + vm.vm_group[len(old):])
                selected.vm_groups = remaining
                selected.save(update_fields=["vm_groups"])
                GroupInventory.rename_vm_group(selected, old, None if kind == "remove" else new)
            return redirect(reverse("instances:index") + "?" + urlencode(path))
        else:
            raise Http404
    else:
        raise Http404
    messages.success(request, _("Inventory updated."))
    return redirect(reverse("computes") + "?" + urlencode(path))


@superuser_only
@require_http_methods(["GET", "POST"])
@transaction.atomic
def placement(request):
    selected = None
    if request.GET.get("change") in ("default", "delete_organization", "move_cluster", "delete_cluster"):
        # Lock in the same order before selecting either side of a default switch.
        list(Cluster.objects.select_for_update().order_by("pk").values_list("pk", flat=True))
        list(Compute.objects.select_for_update().order_by("pk").values_list("pk", flat=True))
    if request.GET.get("manage"):
        if not request.GET["manage"].isascii() or not request.GET["manage"].isdigit() or len(request.GET["manage"]) > 18:
            raise Http404
        selected = get_object_or_404(Cluster.objects.select_for_update(), pk=request.GET["manage"])
    hosts = list(Compute.objects.prefetch_related("tags").order_by("name"))
    if "change" in request.GET:
        from django.contrib import messages
        if request.method != "POST":
            raise Http404
        try:
            with transaction.atomic():
                return edit_inventory(request, selected, hosts)
        except ValueError as err:
            messages.error(request, str(err))
            return redirect("placement")
    if request.GET.get("create") in ("organization", "site", "cluster"):
        return create_branch(request, hosts, request.GET["create"])
    mode = request.GET.get("dialog") if selected else None
    if selected and not mode and "placement_rule" in request.POST:
        rule = request.POST["placement_rule"]
        if rule not in dict(Cluster.POLICIES):
            from django.http import HttpResponseBadRequest
            return HttpResponseBadRequest()
        with audit(request, None, f"Cluster {selected}", f"placement {selected.placement_rule} → {rule}") as entry:
            entry.skip = selected.placement_rule == rule
            selected.placement_rule = rule
            selected.save(update_fields=["placement_rule"])
        return redirect(request.get_full_path())
    if selected and "assign" in request.GET:
        name = request.GET["assign"]
        members = [h.pk for h in hosts if selected.contains(h)]
        guests = Instance.objects.filter(compute_id__in=members, is_template=False)
        if not name or (name not in selected.vm_groups and not guests.filter(vm_group=name).exists()):
            raise Http404
        form = forms.Form(request.POST if request.method == "POST" else None)
        form.fields["guests"] = forms.ModelMultipleChoiceField(
            queryset=guests.exclude(vm_group=name).order_by("name"), widget=forms.CheckboxSelectMultiple,
            label=_("Virtual machines"))
        if form.is_valid():
            for vm in form.cleaned_data["guests"].select_related("compute"):
                if not selected.contains(vm.compute):
                    return render(request, "placement_conflict.html", status=409)
                set_group(request, vm, name)
            return redirect("placement")
        return render(request, "placement.html", {**fleet_tree.tree(request, hosts), "assignment": form,
                      "selected": selected, "group_name": name})
    if selected and "group" in request.GET:
        form = forms.Form(request.POST if request.method == "POST" else None)
        parent = request.GET.get("parent", "")
        if parent and parent not in selected.vm_groups:
            members = [h.pk for h in hosts if selected.contains(h)]
            if not Instance.objects.filter(compute_id__in=members, vm_group=parent, is_template=False).exists():
                raise Http404
        prefix = parent + " / " if parent else ""
        form.fields["name"] = forms.CharField(max_length=80 - len(prefix), label=_("VM group"),
            widget=forms.TextInput(attrs={"class": "form-control"}))
        if form.is_valid():
            name = prefix + form.cleaned_data["name"]
            if " / " in form.cleaned_data["name"] or not name.isprintable():
                raise Http404
            if parent and parent not in selected.vm_groups:
                selected.vm_groups = [*selected.vm_groups, parent]
            if name not in selected.vm_groups:
                with audit(request, None, f"Cluster {selected}", f"create group {name}"):
                    selected.vm_groups.append(name)
                    selected.save(update_fields=["vm_groups"])
            from urllib.parse import urlencode
            from django.urls import reverse
            query = urlencode(dict(site=selected.datacenter, customer=selected.customer, cluster=selected.name, group=name))
            return redirect(reverse("instances:index") + "?" + query)
        return render(request, "placement.html", {**fleet_tree.tree(request, hosts),
            "group_form": form, "selected": selected})
    rename = None
    if not selected and request.GET.get("site") and "cluster" not in request.GET:
        site, org = request.GET["site"], request.GET.get("customer", "")
        rename = forms.Form(request.POST if "rename" in request.POST else None)
        rename.fields["name"] = forms.CharField(max_length=80, initial=org or site,
            label=_("Organization") if org else _("Site"), widget=forms.TextInput(attrs={"class": "form-control"}))
        if rename.is_valid():
            with audit(request, None, f"Inventory {site} {org}", f"rename to {rename.cleaned_data['name']}") as entry:
                if rename_branch(hosts, site, org, rename.cleaned_data["name"]):
                    return redirect("placement")
                entry.skip = True
            rename.add_error("name", _("This name is already in use."))
    default = Cluster.default()
    initial = {"datacenter": request.GET.get("site", default.datacenter), "customer": request.GET.get("customer", default.customer),
               "cluster": request.GET.get("cluster", ""), "hosts": request.GET.getlist("node")}
    for host in hosts:
        if str(host.pk) == request.GET.get("edit"):
            initial = dict(hosts=[host.pk], datacenter=host.site_name, customer=host.customer, cluster=host.cluster)
    revision = ""
    if selected:
        # A stale form must not silently evict hosts added by another administrator.
        placements = [(h.pk, h.site_name, h.customer, h.cluster) for h in hosts]
        revision = sha256(repr((selected.datacenter, selected.customer, selected.name, selected.placement_rule, placements)).encode()).hexdigest()
        initial = dict(datacenter=selected.datacenter, customer=selected.customer, cluster=selected.name,
                       hosts=[h.pk for h in hosts if selected.contains(h)])
    data = request.POST.copy() if request.method == "POST" and "rename" not in request.POST else None
    if data is not None and mode == "members":
        for field in ("datacenter", "customer", "cluster"):
            data[field] = initial[field]
    if data is not None and mode == "edit":
        data.setlist("hosts", [str(pk) for pk in initial["hosts"]])
        if data.get("placement_rule") not in dict(Cluster.POLICIES):
            from django.http import HttpResponseBadRequest
            return HttpResponseBadRequest()
    form = PlacementForm(data, initial=initial)
    creating = "new_cluster" in request.POST
    new_org = "new_org" in request.POST
    if new_org:
        form.fields["customer"].required = True
    if selected or creating or new_org or "new_site" in request.POST:
        form.fields["hosts"].required = False
    if not new_org and "new_site" not in request.POST:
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
            destination = " / ".join(filter(None, (key["customer"] or "Default", key["datacenter"], key["name"])))
            with audit(request, None, f"Inventory {selected or destination}", f"save placement {destination}"):
                Datacenter.objects.get_or_create(name=values["datacenter"])
                if values["customer"] or "new_site" in request.POST:
                    Organization.objects.get_or_create(site=values["datacenter"], name=values["customer"])
                if selected:
                    member_ids = set(members.values_list("pk", flat=True))
                    changes = key.copy()
                    if mode == "edit":
                        changes["placement_rule"] = data["placement_rule"]
                    Cluster.objects.filter(pk=selected.pk).update(**changes)
                    for host in hosts:
                        if selected.contains(host) and host.pk not in member_ids:
                            with audit(request, host, f"Host {host.name}", f"remove from {selected}") as entry:
                                host.default_cluster()
                                Compute.objects.filter(pk=host.pk).update(cluster=host.cluster, datacenter=host.datacenter, customer=host.customer)
                                entry.action += f" → {host.cluster}"
                elif new_org or "new_site" in request.POST:
                    return redirect("placement")
                elif values["cluster"]:
                    Cluster.objects.get_or_create(**key)
                for host in members:
                    if (host.site_name, host.customer, host.cluster) != (key["datacenter"], key["customer"], key["name"]):
                        with audit(request, host, f"Host {host.name}", f"move {host.placement} → {destination}"):
                            Compute.objects.filter(pk=host.pk).update(**values)
                if mode in ("members", "edit"):
                    from django.urls import reverse
                    from urllib.parse import urlencode
                    path = dict(site=key["datacenter"], customer=key["customer"], cluster=key["name"])
                    return redirect(reverse("computes") + "?" + urlencode(path))
                return redirect("placement")
    fields = []
    for key in ("customer", "datacenter", "cluster"):  # as the inventory tree nests them
        form.fields[key].widget.attrs.update({"list": key, "class": "form-control"})
        names = Datacenter.names(hosts) if key == "datacenter" else sorted({getattr(h, key) for h in hosts} - {""})
        if key == "customer":
            names = sorted(set(names).union(Organization.objects.values_list("name", flat=True)))
        if key == "cluster":
            names = sorted(set(names).union(Cluster.objects.values_list("name", flat=True)))
        elif mode == "edit":
            # the existing ones: a new organization or site is made in the tree
            saved = Organization.objects.values_list("site", flat=True) if key == "datacenter" else ()
            names = sorted({*names, *saved, form[key].value() or ""} - {""})
            choices = [(name, name) for name in names]
            if key == "customer":
                choices.insert(0, ("", "Default"))
            form.fields[key].widget = forms.Select(attrs={"class": "form-select"}, choices=choices)
            names = []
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
    if "cluster_id" in request.POST:
        from django.utils.http import url_has_allowed_host_and_scheme

        destination = request.POST.get("next", "")
        with transaction.atomic():
            vm = get_object_or_404(Instance.objects.select_for_update(), pk=pk, is_template=False)
            host = Compute.objects.select_for_update().get(pk=vm.compute_id)
            cluster = get_object_or_404(Cluster, datacenter=host.site_name, customer=host.customer, name=host.cluster)
            if str(cluster.pk) != request.POST["cluster_id"] or request.POST.get("previous_group") != vm.vm_group:
                raise Http404
            # The tree also shows implicit parents of saved or VM-defined paths.
            if name and not any(path == name or path.startswith(name + " / ") for path in cluster.vm_groups):
                members = [h.pk for h in Compute.objects.prefetch_related("tags") if cluster.contains(h)]
                guests = Instance.objects.filter(compute_id__in=members, is_template=False)
                if not any(path == name or path.startswith(name + " / ") for path in guests.values_list("vm_group", flat=True)):
                    raise Http404
            set_group(request, vm, name)
        if destination.startswith("/") and url_has_allowed_host_and_scheme(destination, allowed_hosts=set()):
            return redirect(destination)
        return redirect("instances:instance", pk=vm.pk)
    set_group(request, vm, name.strip())
    return redirect("instances:instance", pk=vm.pk)


def set_group(request, vm, name):
    if vm.vm_group != name:
        with audit_vm(request, vm, f"group {vm.vm_group or '—'} → {name or '—'}"):
            vm.vm_group = name
            vm.save(update_fields=["vm_group"])
