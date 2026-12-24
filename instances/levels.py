"""The dashboard's levels: every organization, the sites of one, the clusters of a site and the hosts of a cluster,
each with the use of what is below it. All of it is what the monitor last read; no host is asked."""
from datetime import timedelta
from urllib.parse import urlencode

from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from .models import HostAlarm, PoolSample

# a level's key in the address, and how a host tells its name there
KEYS = (("customer", lambda host: host.customer or ""), ("site", lambda host: host.site_name), ("cluster", lambda host: host.cluster))
SHOWN = 6  # hosts whose graphs a level above the cluster shows, too


def _query(names):
    return urlencode({key: name for (key, _name), name in zip(KEYS, names)})


def scope(request):
    """The names the address goes down to: () for all, (organization,), (organization, site), or with the cluster."""
    names = []
    for key, _name in KEYS:
        if key not in request.GET:
            break
        names.append(request.GET[key])
    return tuple(names)


def within(hosts, names):
    return [host for host in hosts if all(of(host) == name for (_key, of), name in zip(KEYS, names))]


def newest_pools():
    """{host: its pools as last read this week}."""
    pools = {}
    for row in PoolSample.objects.filter(day__gt=timezone.localdate() - timedelta(days=7)).order_by("day"):
        pools.setdefault(row.compute_id, {})[row.name] = row
    return pools


def _percent(part, whole):
    return round(100 * part / whole) if whole else None


def use(hosts, pools):
    """What the hosts have and use: each host counts by its size, and a pool that hosts of a cluster share once."""
    now = [host.sample for host in hosts if host.fresh and host.sample.online]
    cpu = [(sample.cpu, sample.cores or 1) for sample in now if sample.cpu is not None]
    memory = [(sample.memory, sample.ram) for sample in now if sample.memory is not None]
    sized = bool(memory) and all(ram for _percent_used, ram in memory)
    space = {}
    for host in hosts:
        for name, row in pools.get(host.pk, {}).items():
            space[(*(of(host) for _key, of in KEYS), name, row.capacity)] = row
    capacity, used = (sum(getattr(row, field) for row in space.values()) for field in ("capacity", "used"))
    ram = sum(ram for _percent_used, ram in memory) if sized else 0
    return {
        "cpu": round(sum(value * cores for value, cores in cpu) / sum(cores for _value, cores in cpu)) if cpu else None,
        "cores": sum(sample.cores for sample in now) if now and all(sample.cores for sample in now) else None,
        "memory": round(sum(value * (ram or 1) for value, ram in memory) / sum(ram or 1 for _value, ram in memory)) if memory else None,
        "ram": ram, "ram_used": round(sum(value * ram / 100 for value, ram in memory)) if sized else 0,
        "storage": _percent(used, capacity), "capacity": capacity, "used": used,
        "online": len(now), "unreachable": sum(host.fresh and not host.sample.online for host in hosts),
        "unknown": sum(not host.fresh for host in hosts), "maintenance": sum(bool(host.maintenance_since) for host in hosts),
    }


def cpu_line(hosts):
    """The hosts' CPU of the last day as the points of an SVG 600 wide and 100 high (dashboard.trends)."""
    from .dashboard import drawn

    slots = {}
    for host in hosts:
        weight = host.sample.cores if host.sample and host.sample.cores else 1
        for slot, value in host.slots.get("cpu", {}).items():
            total = slots.setdefault(slot, [0, 0])
            total[0] += value * weight
            total[1] += weight
    return drawn({slot: total / weight for slot, (total, weight) in slots.items()}, 100)


def overview(names, hosts, guests):
    """The level of the names: its crumbs, the use of its hosts and a card for each part below it, with the number of
    VMs on each host in guests. hosts: the level's own (within), with their trends."""
    depth, pools = len(names), newest_pools()
    alarms = {}
    for pk in HostAlarm.objects.filter(resolved_at=None, compute__in=[host.pk for host in hosts]).values_list("compute_id", flat=True):
        alarms[pk] = alarms.get(pk, 0) + 1
    level = {
        "depth": depth, "name": (names[-1] or _("Default")) if names else "", "query": _query(names),
        "crumbs": [{"name": name or _("Default"), "url": "?" + _query(names[:index + 1])} for index, name in enumerate(names)],
        "use": use(hosts, pools), "hosts": len(hosts), "vms": sum(guests.get(host.pk, 0) for host in hosts),
        "alarms": sum(alarms.values()), "title": [_("Organizations"), _("Sites"), _("Clusters"), ""][depth],
        "icon": ["people", "buildings", "diagram-3", ""][depth], "cards": [],
        "page": reverse("computes") + "?" + _query(names)}
    if depth == len(KEYS):
        return level
    of = KEYS[depth][1]
    for name in sorted({of(host) for host in hosts}, key=str.casefold):
        own = within(hosts, (*names, name))
        below = [("sites", 1), ("clusters", 2)][depth:]
        level["cards"].append({
            "name": name or _("Default"), "url": "?" + _query((*names, name)), "use": use(own, pools), "hosts": len(own),
            "vms": sum(guests.get(host.pk, 0) for host in own), "alarms": sum(alarms.get(host.pk, 0) for host in own),
            "line": cpu_line(own), **{what: len({tuple(key(host) for _key, key in KEYS[:index + 1]) for host in own}) for what, index in below}})
    return level
