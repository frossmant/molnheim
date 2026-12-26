"""What a new VM may take on a host, as the pages show it before one is made: spare.refuse decides."""
import time

from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from admin.decorators import superuser_only

from . import focus, spare
from .failover import group_of
from .models import Cluster, Compute


def left(host):
    """[{host, group, size, used, yes, no, kept}] of the host, first, and of the others of its cluster that take VMs. In KiB: yes and no are the most that a new VM
    in the redundancy group and one outside it may take, kept what its group keeps free there. group is "" where no room is kept: then a VM may take more."""
    from .redundancy import standing_by

    cluster = Cluster.of(host)
    waiting, rows, seen = standing_by(cluster) if cluster else (), [], {}
    for other in [host, *(other for other in (focus.members(cluster) if cluster else []) if other.pk != host.pk and other.pk not in waiting)]:
        if other.maintenance or other.read_only or other.off_since:
            continue
        hosts = spare.kept(other)
        key = tuple(sorted(one.pk for one in hosts)) or (other.pk,)
        if key not in seen:
            seen[key] = spare.read(hosts or [other])
            if seen[key] and hosts:
                spare.promised(seen[key][1], cluster.reserved, "", time.time())
        if (found := seen[key]) is None:
            continue
        size, used = found[0][other.pk], sum(found[1][other.pk].values())
        free = max(0, size - spare.own(cluster) - used)
        row = {"host": other.pk, "name": other.name, "group": "", "size": size, "used": used, "yes": free, "no": free, "kept": 0}
        if hosts:
            rules = spare.Rules(hosts)
            row.update(group=group_of(cluster, other.pk)["name"], **{key: spare.largest(found, rules, other.pk, key == "yes") for key in ("yes", "no")})
            row["kept"] = free - row["no"]
        rows.append(row)
    return rows


@never_cache
@superuser_only
@require_GET
def room(request, compute_id):
    host = get_object_or_404(Compute, pk=compute_id)
    rows = left(host)
    return JsonResponse({"here": next((row for row in rows if row["host"] == host.pk), None), "others": [row for row in rows if row["host"] != host.pk]})
