"""What a new VM may take on a host, as the pages show it before one is made: spare.refuse decides."""
import time

from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from admin.decorators import superuser_only

from . import focus, pool, spare
from .failover import groups_of, key
from .models import Cluster, Compute


def left(host):
    """[{host, group, size, used, inside, no, kept}] of the host, first, and of the others of its cluster that take VMs. In KiB: inside is the most that a new VM may take
    in each redundancy group that keeps room, {its key: KiB} and "yes" for the one that a VM is in without choosing; no the same of any other VM; kept what
    these groups keep free there. group names them, and is "" where no room is kept: then a VM may take more."""
    from .redundancy import standing_by

    cluster = Cluster.of(host)
    waiting, rows, seen = standing_by(cluster) if cluster else (), [], {}
    for other in [host, *(other for other in (focus.members(cluster) if cluster else []) if other.pk != host.pk and other.pk not in waiting)]:
        if other.maintenance or other.read_only or other.off_since:
            continue
        hosts = spare.kept(other)
        team = tuple(sorted(one.pk for one in hosts)) or (other.pk,)
        if team not in seen:
            seen[team] = spare.read(hosts or [other])
            if seen[team] and hosts:
                spare.promised(seen[team][1], cluster.reserved, "", time.time())
        if (found := seen[team]) is None:
            continue
        size, used = found[0][other.pk], sum(found[1][other.pk].values())
        free = max(0, size - spare.own(cluster) - used)
        row = {"host": other.pk, "name": other.name, "group": "", "size": size, "used": used, "inside": {}, "no": free, "kept": 0}
        if hosts:
            rules = spare.Rules(hosts)
            keeping = [group for group in groups_of(cluster, other.pk) if group.get("room")]
            row.update(group=", ".join(group["name"] for group in keeping), inside={key(group): spare.largest(found, rules, other.pk, key(group)) for group in keeping}, no=spare.largest(found, rules, other.pk))
            if (usual := focus.picked(cluster, other.pk, "yes")) in row["inside"]:
                row["inside"]["yes"] = row["inside"][usual]
            row["kept"] = free - row["no"]
        account = cluster.account if cluster else {"mode": pool.TELL, "cpu": 0}
        row["strict"], row["cpus"] = account["mode"] != pool.TELL, None
        if account["cpu"] and (load := pool.load([other]).get(other.pk)):
            limit = int(load["cpus"] * account["cpu"])
            row["cpus"], row["cpu_limit"] = max(0, limit - pool._taken(load, account["mode"], at=1)), limit
        rows.append(row)
    return rows


@never_cache
@superuser_only
@require_GET
def room(request, compute_id):
    host = get_object_or_404(Compute, pk=compute_id)
    rows, cluster = left(host), Cluster.of(host)
    shares = pool.shares(cluster) if cluster else {}
    return JsonResponse({"here": next((row for row in rows if row["host"] == host.pk), None), "others": [row for row in rows if row["host"] != host.pk],
                         "shares": [{"group": path, "memory": max(0, share["most"] - share["memory"]) if share["most"] else None, "cpus": max(0, share["most_cpus"] - share["cpus"]) if share["most_cpus"] else None}
                                    for path, share in shares.items()]})
