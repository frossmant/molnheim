"""Inventory branches and matching list scopes share the same placement fields."""
from urllib.parse import urlencode

from django.db.models import prefetch_related_objects

from .models import Cluster, Datacenter


def scoped(request, hosts):
    if not request.user.is_superuser or "site" not in request.GET:
        return hosts
    prefetch_related_objects(hosts, "tags")
    q = request.GET
    return [h for h in hosts if h.site_name == q["site"]
            and ("customer" not in q or h.customer == q["customer"])
            and ("cluster" not in q or h.cluster == q["cluster"])
            and ("node" not in q or str(h.pk) == q["node"])]


def tree(request, hosts, guests=False, rows=()):
    if not request.user.is_superuser:
        return {}
    prefetch_related_objects(hosts, "tags")
    from instances.dashboard import latest
    states = {row.pk: getattr(row, "info", None) for row in rows}
    samples = {h.pk: h for h in latest()}
    prefetch_related_objects(hosts, "instance_set")
    scope = {k: request.GET[k] for k in ("site", "customer", "cluster", "node") if k in request.GET}

    def branch(name, icon, path):
        return dict(name=name, icon=icon, query=urlencode(path), active=scope == path,
                    children={}, hosts=[], count=0)

    sites = {name: branch(name, "buildings", {"site": name}) for name in Datacenter.names(hosts)}
    saved_clusters = list(Cluster.objects.all())
    for saved in saved_clusters:
        site = saved.datacenter
        parent = sites.setdefault(site, branch(site, "buildings", {"site": site}))
        path = {"site": site, "customer": saved.customer}
        if saved.customer:
            parent = parent["children"].setdefault(("customer", saved.customer), branch(saved.customer, "people", path))
        path["cluster"] = saved.name
        item = branch(saved.name, "diagram-3", path)
        parent["children"][("cluster", saved.name)] = item
    for host in hosts:
        path = {"site": host.site_name}
        parent = sites[host.site_name]
        sample = samples.get(host.pk)
        host.tree_online = sample.sample.online if sample and sample.fresh else None
        host.tree_vms = sorted((vm for vm in host.instance_set.all() if not vm.is_template), key=lambda vm: vm.name)
        for vm in host.tree_vms:
            vm.tree_info = states.get(vm.pk)
        count = len(host.tree_vms) if guests else 1
        parent["count"] += count
        for key, icon in (("customer", "people"), ("cluster", "diagram-3")):
            name = getattr(host, key)
            path[key] = name
            if name:
                parent = parent["children"].setdefault((key, name), branch(name, icon, path))
                parent["count"] += count
        path["node"] = host.pk
        host.tree_query = urlencode(path)
        host.tree_active = str(host.pk) == scope.get("node")
        parent["hosts"].append(host)

    def ordered(nodes):
        for node in nodes.values():
            node["children"] = ordered(node["children"])
        return sorted(nodes.values(), key=lambda node: node["name"])

    title = " / ".join(filter(None, (scope.get("site"), scope.get("customer"), scope.get("cluster"),
                                     next((h.name for h in hosts if h.tree_active), ""))))
    active_cluster = next((c.pk for c in saved_clusters if scope == {
        "site": c.datacenter, "customer": c.customer, "cluster": c.name}), None)
    return {"active_cluster": active_cluster, "scope_title": title, "branches": ordered(sites), "scope_query": urlencode(scope), "guest_view": guests}
