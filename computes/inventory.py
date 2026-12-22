"""Inventory branches and matching list scopes share the same placement fields."""
from urllib.parse import urlencode

from django.db.models import prefetch_related_objects

from .models import Cluster, Compute, Datacenter, Organization


def scoped(request, hosts):
    if not request.user.is_superuser or "site" not in request.GET:
        return hosts
    prefetch_related_objects(hosts, "tags")
    q = request.GET
    return [h for h in hosts if h.site_name == q["site"]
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
    return tree(request, list(Compute.objects.order_by("name")), guests=bool(vm), selected=scope, current=vm)


def tree(request, hosts, guests=False, rows=(), selected=None, current=None):
    if not request.user.is_superuser:
        return {}
    from instances.dashboard import latest
    from instances.models import Instance

    prefetch_related_objects(hosts, "tags")
    states = {row.pk: getattr(row, "info", None) for row in rows}
    samples = {} if guests else {h.pk: h for h in latest()}
    scope = selected or {k: request.GET[k] for k in ("site", "customer", "cluster", "node", "group") if k in request.GET}
    sites = {}
    saved_clusters = list(Cluster.objects.all())

    def child(nodes, kind, name, path):
        return nodes.setdefault((kind, name), dict(kind=kind, name=name, query=urlencode(path),
            active=not current and path == scope, children={}, vms=[], count=0))

    def parent(site, org="", cluster=""):
        path = {"site": site}
        node = child(sites, "site", site, path)
        lineage = [node]
        path["customer"] = org
        if org:
            node = child(node["children"], "organization", org, path)
            lineage.append(node)
        path["cluster"] = cluster
        if cluster:
            node = child(node["children"], "cluster", cluster, path)
            lineage.append(node)
        return path, lineage

    for name in Datacenter.names(hosts):
        parent(name)
    for org in Organization.objects.all():
        parent(org.site, org.name)
    for saved in saved_clusters:
        parent(saved.datacenter, saved.customer, saved.name)

    group_names = set()
    guests_by_host = {}
    if guests:
        for vm in Instance.objects.filter(compute__in=hosts, is_template=False).only(
                "pk", "name", "compute_id", "vm_group").order_by("name"):
            guests_by_host.setdefault(vm.compute_id, []).append(vm)
    title = [scope.get(k) for k in ("site", "customer", "cluster")]
    for host in hosts:
        path, lineage = parent(host.site_name, host.customer, host.cluster)
        if str(host.pk) == scope.get("node"):
            title.append(host.name)
        if not guests or not host.cluster:
            path["node"] = str(host.pk)
            node = child(lineage[-1]["children"], "host", host.name, path)
            node["pk"] = host.pk
            sample = samples.get(host.pk)
            node["online"] = sample.sample.online if sample and sample.fresh else None
            lineage.append(node)
        members = guests_by_host.get(host.pk, [])
        for node in lineage:
            node["count"] += len(members) if guests else 1
        for vm in members:
            node = lineage[-1]
            if vm.vm_group:
                if current and (current.compute_id == host.pk or current.compute.shares_cluster(host)):
                    group_names.add(vm.vm_group)
                node = child(node["children"], "group", vm.vm_group, dict(path, group=vm.vm_group))
                node["count"] += 1
            vm.tree_info = states.get(vm.pk)
            node["vms"].append(vm)

    def ordered(nodes):
        for node in nodes.values():
            node["children"] = ordered(node["children"])
            node["vms"].sort(key=lambda vm: vm.name.casefold())
        return sorted(nodes.values(), key=lambda node: (node["kind"] == "host", node["name"].casefold()))

    title.append(scope.get("group"))
    physical = {k: v for k, v in scope.items() if k != "group"}
    logical = physical.copy()
    if logical.get("cluster"):
        logical.pop("node", None)
    active_cluster = next((c.pk for c in saved_clusters if physical == {
        "site": c.datacenter, "customer": c.customer, "cluster": c.name}), None)
    return {"branches": ordered(sites), "scope_query": urlencode(scope), "guest_view": guests,
            "scope_title": " / ".join(filter(None, title)), "active_cluster": active_cluster,
            "physical_query": urlencode(physical), "logical_query": urlencode(logical),
            "group_names": sorted(group_names), "current_vm": current, "scope_group": scope.get("group")}
