"""Inventory branches and matching list scopes share the same placement fields."""
from urllib.parse import urlencode

from django.db.models import Q, prefetch_related_objects
from django.utils.translation import gettext as _

from . import powersave
from .models import Cluster, Compute, Datacenter, Organization


def group_members(vms, group):
    """Match the full path or a descendant, excluding siblings with a common prefix."""
    return vms.filter(Q(vm_group=group) | Q(vm_group__startswith=group + " / "))


def branches(hosts, clusters):
    """Include empty organizations, sites and legacy sites without an owner."""
    pairs = set(Organization.objects.values_list("name", "site"))
    pairs.update((c.customer, c.datacenter) for c in clusters)
    pairs.update((h.customer, h.site_name) for h in hosts)
    linked = {site for _, site in pairs}
    pairs.update(("", site) for site in Datacenter.names(hosts) if site not in linked)
    return pairs


def scoped(request, hosts):
    if not request.user.is_superuser or not ({"site", "customer"} & request.GET.keys()):
        return hosts
    prefetch_related_objects(hosts, "tags")
    q = request.GET
    return [h for h in hosts if ("site" not in q or h.site_name == q["site"])
            and ("customer" not in q or h.customer == q["customer"])
            and ("cluster" not in q or h.cluster == q["cluster"])
            and ("node" not in q or str(h.pk) == q["node"])]


def detail(request, host, vm=None):
    if not request.user.is_superuser:
        return {}
    scope = dict(site=host.site_name, customer=host.customer, cluster=host.cluster)
    if not vm or not host.cluster:
        scope["node"] = str(host.pk)
    if vm and vm.vm_group:
        scope["group"] = vm.vm_group
    return tree(request, list(Compute.objects.order_by("name")), selected=scope, current=vm)


def tree(request, hosts, rows=(), selected=None, current=None, summarize=False):
    if not request.user.is_superuser:
        return {}
    from instances.dashboard import latest
    from instances.models import Instance

    prefetch_related_objects(hosts, "tags")
    from instances.activity import inventory_activity

    activities = inventory_activity()
    states = {row.pk: getattr(row, "info", None) for row in rows}
    samples = {h.pk: h for h in latest()}
    scope = selected or {k: request.GET[k] for k in ("site", "customer", "cluster", "node", "group", "logical") if k in request.GET}
    organizations = {}
    saved_clusters = list(Cluster.objects.all())

    def child(nodes, kind, name, path):
        return nodes.setdefault((kind, path.get("customer"), name), dict(kind=kind, name=name, query=urlencode(path),
            active=not current and path == scope, children={}, vms=[], count=0))

    def parent(site, org="", cluster=""):
        organization = child(organizations, "organization", org or "Default", {"customer": org})
        if not site:
            return
        path = {"site": site, "customer": org}
        node = child(organization["children"], "site", site, path)
        lineage = [organization, node]
        if cluster:
            path["cluster"] = cluster
            lineage.append(child(node["children"], "cluster", cluster, path))
        return path, lineage

    def section(cluster, path, kind):
        label = _("Physical") if kind == "physical" else _("Logical")
        if kind == "logical":
            path = dict(path, logical="1")
        branch = child(cluster["children"], kind, label, path)
        branch.update(active=kind == "logical" and path == scope, cluster_id=cluster.get("pk"))
        return branch

    def folder(root, path, group, increment=0):
        names = []
        for part in group.split(" / "):
            names.append(part)
            full = " / ".join(names)
            node = child(root["children"], "group", part, dict(path, group=full))
            node.update(cluster_id=root.get("cluster_id"), full=full)
            node["count"] += increment
            root = node
        return root

    for org, site in branches(hosts, saved_clusters):
        parent(site, org)
    group_names = set()
    for saved in saved_clusters:
        path, lineage = parent(saved.datacenter, saved.customer, saved.name)
        if saved.is_default:
            for node in lineage:
                node["protected"] = True
        lineage[-1]["pk"] = saved.pk
        section(lineage[-1], path, "physical")
        logical = section(lineage[-1], path, "logical")
        for group in saved.vm_groups:
            folder(logical, path, group)
        if current and saved.contains(current.compute):
            group_names.update(saved.vm_groups)

    guests_by_host = {}
    for vm in Instance.objects.filter(compute__in=hosts, is_template=False).only(
                "pk", "name", "compute_id", "vm_group", "uuid", "is_template", "config_differs", "disk_warning", "agent_issue",
                "disk_acknowledged", "agent_acknowledged").order_by("name"):
        guests_by_host.setdefault(vm.compute_id, []).append(vm)
    shut = powersave.closing([vm for part in guests_by_host.values() for vm in part])
    title = [scope.get("customer") or "Default"] if "customer" in scope else []
    title.extend([scope.get("site"), scope.get("cluster")])
    for host in hosts:
        path, lineage = parent(host.site_name, host.customer, host.cluster)
        for node in lineage:
            node["has_hosts"] = True
        if str(host.pk) == scope.get("node"):
            title.append(host.name)
        physical = section(lineage[-1], path, "physical")
        physical["count"] += 1
        logical = section(lineage[-1], path, "logical")
        node = child(physical["children"], "host", host.name, dict(path, node=str(host.pk)))
        node["pk"] = host.pk
        sample = samples.get(host.pk)
        node["off"] = host.off_since is not None
        node["online"] = sample.sample.online if sample and sample.fresh else None
        if summarize:
            for ancestor in lineage:
                ancestor.setdefault("members", []).append((host, sample.sample if node["online"] else None))
        members = guests_by_host.get(host.pk, [])
        for node in lineage:
            node["count"] += len(members)
        logical["count"] += len(members)
        for vm in members:
            node = logical
            vm.rests = powersave.told(shut[vm.pk]) if vm.pk in shut else ""
            if vm.vm_group:
                if current and (current.compute_id == host.pk or current.compute.shares_cluster(host)):
                    group_names.add(vm.vm_group)
                node = folder(logical, path, vm.vm_group, 1)
            vm.activity = activities.get(str(vm.uuid))
            vm.tree_host = host.name
            vm.tree_info = states.get(vm.pk)
            node["vms"].append(vm)

    def ordered(nodes):
        for node in nodes.values():
            node["children"] = ordered(node["children"])
            node["vms"].sort(key=lambda vm: vm.name.casefold())
        return sorted(nodes.values(), key=lambda node: (node["kind"] != "physical", node["name"].casefold()))

    logical = scope.get("logical") == "1" and not scope.get("group")
    title.append(_("Logical") if logical else scope.get("group"))
    physical = {k: v for k, v in scope.items() if k not in ("group", "logical")}
    active_cluster = next((c.pk for c in saved_clusters if physical == {
        "site": c.datacenter, "customer": c.customer, "cluster": c.name}), None)
    return {"branches": ordered(organizations), "scope_query": urlencode(scope),
            "scope_title": " / ".join(filter(None, title[2:] if active_cluster else title)), "active_cluster": active_cluster,
            "physical_query": urlencode(physical),
            "group_names": sorted(group_names), "current_vm": current, "scope_group": scope.get("group") or logical, "logical_root": logical}


def choose_host(hosts, rule):
    """Rank eligible hosts by running allocations, with stable ties."""
    if rule == "manual":
        return None
    ranked = []
    for host in hosts:
        if host.status is not True or host.maintenance or host.read_only:
            continue
        data = host.shown_capacity
        if not data or not data.get("memory") or not data.get("cpus"):
            continue
        ram, cpu = data["memory"], data["cpus"]
        used = data.get("assigned", {}).get("running")
        allocated = data.get("vcpus", {}).get("running")
        if used is None or allocated is None or used >= ram:
            continue
        pressure = max(used / ram, allocated / cpu)
        score = {"memory": used - ram, "cpu": allocated - cpu, "balanced": pressure}[rule]
        ranked.append((score, pressure, host.pk))
    return min(ranked)[2] if ranked else None


def cluster_totals(scope, computes, instances, loads, sizes):
    """Include empty clusters and count capacity only where hosts reported it."""
    from collections import Counter

    running = Counter(vm.compute_id for vm in instances if vm.info and vm.info[0] == 1)
    rows = {}

    def row(site, customer, cluster):
        key = (site, customer, cluster)
        query = dict(site=site, customer=customer, cluster=cluster)
        return rows.setdefault(key, dict(query=urlencode(query), placement=" / ".join((customer or "Default", site, cluster)),
                                         hosts=0, online=0, running=0, memory=0, capacity=0, vcpus=0, cpus=0,
                                         maintenance=0, members=[]))

    if "node" not in scope:
        for saved in Cluster.objects.all():
            path = dict(site=saved.datacenter, customer=saved.customer, cluster=saved.name)
            if all(path[k] == v for k, v in scope.items()):
                row(**path)
    for host in computes:
        total = row(host.site_name, host.customer, host.cluster)
        total["hosts"] += 1
        total["maintenance"] += int(bool(host.maintenance))
        if host.pk in sizes:
            memory, cpus = sizes[host.pk]
            assigned, vcpus = loads[host.pk]
            total["members"].append(host)
            total["online"] += 1
            total["running"] += running[host.pk]
            total["memory"] += assigned * 1024
            total["capacity"] += memory * 1024
            total["vcpus"] += vcpus
            total["cpus"] += cpus
    for total in rows.values():
        total.update(reserve_capacity(total.pop("members"), total["hosts"]))
    return [rows[key] for key in sorted(rows)]


def reserve_capacity(hosts, expected):
    """Estimate aggregate spare resources after the worst single host loss."""
    eligible = []
    demand_ram = demand_cpu = 0
    if len(hosts) != expected:
        return {"reserve": "unknown", "incomplete": True}
    for host in hosts:
        data = getattr(host, "shown_capacity", None) or {}
        ram = data.get("assigned", {}).get("running")
        cpu = data.get("vcpus", {}).get("running")
        if ram is None or cpu is None or not data.get("memory") or not data.get("cpus"):
            return {"reserve": "unknown", "incomplete": True}
        demand_ram += ram
        demand_cpu += cpu
        if not host.maintenance and not host.read_only:
            eligible.append((data["memory"], data["cpus"]))
    if len(eligible) < 2:
        return {"reserve": "single"}
    # Worst loss can be a different host for each resource.
    memory, cpus = zip(*eligible)
    free = sum(memory) - max(memory) - demand_ram
    cores = sum(cpus) - max(cpus) - demand_cpu
    return dict(reserve="ok" if min(free, cores) >= 0 else "low",
                ram_margin=abs(free), deficit=free < 0, cpu_margin=cores)
