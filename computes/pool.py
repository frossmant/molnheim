"""The resource pool of a cluster: one account of its memory, processors and storage, from which all is taken: the VMs, those that are off too, what its
redundancy groups keep free (computes.spare) and what is left to the hosts. As the cluster says (Cluster.account), the panel only tells when more is given
away than there is, or refuses it, whatever would take it: a VM that is made, cloned, imported, restored, started, moved or given more."""
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from django.contrib import messages
from django.db import close_old_connections, transaction
from django.db.models import OuterRef, Subquery
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, gettext_noop
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods
from libvirt import VIR_CONNECT_LIST_DOMAINS_ACTIVE, libvirtError
from lxml import etree

from admin.decorators import superuser_only
from logs.audit import audit
from molnheim.middleware import same_origin_referer
from operations.utils import say, words
from vrtManager import util

from .models import Cluster

logger = logging.getLogger(__name__)
TELL, RUNNING, ALL = "tell", "running", "all"
MODES = ((TELL, gettext_lazy("Only tell"), gettext_lazy("Nothing is refused. The page and Health tell when more is given away than there is.")),
         (RUNNING, gettext_lazy("Refuse, counting the VMs that are on"), gettext_lazy("A VM is not started, moved or made where its memory or processors would be more than what is left.")),
         (ALL, gettext_lazy("Refuse, counting all VMs"), gettext_lazy("Those that are off count too, so all VMs can be on at once, also after a power cut. Nothing is given away twice.")))
EVERY = 1800  # seconds between two looks of the worker
_running = None


def size_of(xml):
    """(KiB, vCPUs) that a definition asks for at most."""
    from .spare import memory

    try:
        return memory(xml), int(etree.fromstring(xml).findtext("vcpu") or 0)
    except (etree.Error, ValueError):
        return 0, 0


def load(hosts):
    """{host: {size: KiB, cpus, on: {uuid: (KiB, vCPUs)}, off: the same of those that are off}}, without a host that does not answer."""
    from instances.models import Instance, SavedConfig

    found = {}
    for host in hosts:
        try:
            if host.status is not True:
                continue
            info = host.connection.getInfo()
            on = {}
            for dom in host.connection.listAllDomains(VIR_CONNECT_LIST_DOMAINS_ACTIVE):
                facts = dom.info()
                on[dom.UUIDString()] = facts[1], facts[3] if len(facts) > 3 else 0
            found[host.pk] = {"size": int(info[1]) << 10, "cpus": int(info[2]) if len(info) > 2 else 0, "on": on, "off": {}}
        except libvirtError:
            continue
    newest = SavedConfig.objects.filter(instance=OuterRef("pk")).values("xml")[:1]
    for pk, uuid, xml in Instance.objects.filter(compute__in=found, is_template=False).annotate(saved=Subquery(newest)).values_list("compute", "uuid", "saved"):
        if xml and uuid not in found[pk]["on"]:
            found[pk]["off"][uuid] = size_of(xml)
    return found


def _taken(row, mode, but="", at=0):
    """What VMs take of a host, memory (at 0) or vCPUs (1), without the VM but."""
    return sum(size[at] for uuid, size in (row["on"] | (row["off"] if mode == ALL else {})).items() if uuid != but)


@transaction.atomic
def refuse(host, uuid, need, cpus=0):
    """Refuses a VM (uuid; "": a new one) of that memory (KiB) and so many vCPUs on the host when the pool does not have them there. What it has already is its own."""
    from .spare import PROMISED, promised

    cluster = Cluster.of(host)
    if cluster is None or cluster.account["mode"] == TELL:
        return
    cluster = Cluster.objects.select_for_update().get(pk=cluster.pk)
    account, row = cluster.account, load([host]).get(host.pk)
    if row is None:
        return
    now, there = time.time(), {host.pk: {key: size[0] for key, size in row["on"].items()}}
    held = promised(there, cluster.reserved, uuid, now)  # let through a moment ago, and not there yet
    row["on"] |= {key: (need_, row["on"].get(key, row["off"].get(key, (0, 0)))[1]) for key, need_ in there[host.pk].items()}
    row["off"] = {key: size for key, size in row["off"].items() if key not in row["on"]}
    had = row["on"].get(uuid) or (row["off"].get(uuid) if account["mode"] == ALL else None) or (0, 0)
    limit = row["cpus"] * account["cpu"]
    for at, asked, most in ((0, need, row["size"] - (account["own"] << 20)), (1, cpus, limit)):
        # one that is in the account already may start as long as those that are on leave room for it
        mode = RUNNING if uuid and asked <= had[at] else account["mode"]
        left = most - _taken(row, mode, uuid, at)
        if not most or not asked or asked <= left or uuid in row["on"] and asked <= had[at]:
            continue
        if at:
            raise util.OperationError(gettext_noop("The resource pool of %(cluster)s has %(left)s vCPUs left on %(host)s, and the VM takes %(need)s."),
                                      cluster=cluster.name, host=host.name, left=max(0, int(left)), need=asked)
        raise util.OperationError(gettext_noop("The resource pool of %(cluster)s has %(left)s GiB of memory left on %(host)s, and the VM takes %(need)s GiB."),
                                  cluster=cluster.name, host=host.name, left=f"{max(0, left) / 2**20:.1f}", need=f"{asked / 2**20:.1f}")
    if uuid and uuid not in row["on"]:
        held[uuid] = {"host": host.pk, "need": need, "until": now + PROMISED}
        Cluster.objects.filter(pk=cluster.pk).update(reserved=held)


def refuse_more(instance, kib=0, cpus=0):
    """Refuses more memory or vCPUs for a VM than the pool has. One that is off is looked at when it starts, where those that are off do not count."""
    cluster = Cluster.of(instance.compute)
    if cluster and (cluster.account["mode"] == ALL or cluster.account["mode"] == RUNNING and instance.proxy.instance.isActive()):
        refuse(instance.compute, instance.uuid, kib, cpus)


def _part(value, whole):
    return round(100 * max(0, value) / whole, 2) if whole else 0


def account(cluster, members):
    """{rows: [{host, memory: {size, own, on, off, kept, free, over}, cpus: {limit, on, off, free, over}, stands, away}], total: the same of the hosts that VMs run on,
    silent: hosts that do not answer}. Memory in KiB."""
    from . import spare
    from .failover import group_of
    from .redundancy import standing_by

    say_, found, waiting, rows = cluster.account, load(members), standing_by(cluster), []
    kept, together = {}, {}
    for hosts in spare.rooms(cluster, members):
        if len(hosts) > 1 and all(host.pk in found and not host.maintenance for host in hosts):
            taken = {host.pk: found[host.pk]["size"] for host in hosts}, {host.pk: {uuid: size[0] for uuid, size in (found[host.pk]["on"] | (found[host.pk]["off"] if say_["mode"] == ALL else {})).items()} for host in hosts}
            rules = spare.Rules(hosts)
            for host in hosts:
                free = max(0, taken[0][host.pk] - rules.keep - sum(taken[1][host.pk].values()))
                kept[host.pk] = free - spare.largest(taken, rules, host.pk, False)
            # in the sum one after another: what fills one host is no room for the VMs of the next any more
            for host in hosts:
                if host.pk in waiting:
                    continue
                free = max(0, taken[0][host.pk] - rules.keep - sum(taken[1][host.pk].values()))
                most = spare.largest(taken, rules, host.pk, False)
                together[host.pk] = free - most
                rules.stay.add(f"filled-{host.pk}")
                taken[1][host.pk][f"filled-{host.pk}"] = most
    for host in members:
        if host.pk not in found:
            continue
        row, group = found[host.pk], group_of(cluster, host.pk)
        own = say_["own"] << 20
        on, off = sum(size[0] for size in row["on"].values()), sum(size[0] for size in row["off"].values())
        counted = on + (off if say_["mode"] == ALL else 0)
        left = row["size"] - own - counted
        limit = int(row["cpus"] * say_["cpu"])
        on_cpus, off_cpus = sum(size[1] for size in row["on"].values()), sum(size[1] for size in row["off"].values())
        counted_cpus = on_cpus + (off_cpus if say_["mode"] == ALL else 0)
        rows.append({"host": host, "group": group["name"] if group else "", "stands": host.pk in waiting, "away": bool(host.maintenance), "vms": len(row["on"]), "resting": len(row["off"]),
                     "memory": {"size": row["size"], "own": own, "on": on, "off": off, "kept": min(kept.get(host.pk, 0), max(0, left)), "free": max(0, left - kept.get(host.pk, 0)),
                                "over": max(0, -left), "all_over": max(0, on + off + own - row["size"])},
                     "cpus": {"cores": row["cpus"], "limit": limit, "on": on_cpus, "off": off_cpus, "free": max(0, limit - counted_cpus), "over": max(0, counted_cpus - limit) if limit else 0}})
    use = [row for row in rows if not row["stands"] and not row["away"]]
    total = {part: {key: sum(row[part][key] for row in use) for key in use[0][part]} for part in ("memory", "cpus")} if use else None
    if total:
        more = sum(together.get(row["host"].pk, 0) - row["memory"]["kept"] for row in use if row["host"].pk in together)
        total["memory"]["kept"], total["memory"]["free"] = total["memory"]["kept"] + more, max(0, total["memory"]["free"] - more)
    for one in [*rows, *([total] if total else [])]:
        memory, cpus = one["memory"], one["cpus"]
        memory["parts"] = [(key, _part(memory[key], memory["size"])) for key in ("own", "on", "off", "kept") if key != "off" or say_["mode"] == ALL]
        cpus["parts"] = [(key, _part(cpus[key], cpus["limit"])) for key in ("on", "off") if key != "off" or say_["mode"] == ALL]
    return {"rows": rows, "total": total, "silent": [host for host in members if host.pk not in found]}


def _gib(kib):
    return f"{kib / 2**20:.1f}"


def conflicts(cluster, members, found=None, gravest=False):
    """[a message] of where more is given away than there is. gravest: only what is so now, for Health, which has findings of its own for the rest."""
    from . import spare

    found, told = found or account(cluster, members), []
    for row in found["rows"]:
        name, memory, cpus = row["host"].name, row["memory"], row["cpus"]
        if memory["over"]:
            told.append(say(gettext_noop("%(host)s: %(over)s GiB of memory more is given to VMs than it has"), host=name, over=_gib(memory["over"])))
        elif memory["all_over"] and not gravest:
            told.append(say(gettext_noop("%(host)s: its VMs that are off cannot all be started, %(over)s GiB of memory is missing"), host=name, over=_gib(memory["all_over"])))
        if cpus["over"]:
            told.append(say(gettext_noop("%(host)s: its VMs have %(over)s vCPUs more than %(limit)s, the most you allow"), host=name, over=cpus["over"], limit=cpus["limit"]))
    if gravest:
        return told
    by_pk = {host.pk: host for host in members}
    for group in cluster.redundancy:
        hosts = [by_pk[pk] for side in group["sides"] for pk in side["hosts"] if pk in by_pk]
        if len(hosts) < 2 or any(host.maintenance for host in hosts):
            continue
        if short := spare.lacking(hosts):
            names = ", ".join(host.name for host in short)
            told.append(say(gettext_noop("%(group)s: the redundant VMs of these hosts do not all fit on the others if one is lost: %(hosts)s"), group=group["name"], hosts=names))
    for pool in cluster.pool_seen.get("storage", ()):
        if pool["promised"] > pool["capacity"]:
            told.append(say(gettext_noop("Storage pool %(pool)s: its disks may grow to %(over)s GiB more than it holds"), pool=pool["name"], over=round((pool["promised"] - pool["capacity"]) / 2**30)))
    return told


def _volumes(host):
    """[{name, where, capacity, used, promised}] in bytes, of the host's active pools that VMs' disks are in; promised: what these may grow to."""
    from storages.models import managed_pool
    from vmbackups.models import BackupTargetPool

    found, backup = [], set(BackupTargetPool.objects.filter(compute=host).values_list("pool", flat=True))
    for pool in host.connection.listAllStoragePools(2):  # the active ones
        name = pool.name()
        if name in backup or managed_pool(host, name):
            continue
        tree, (_state, capacity, used, _free) = etree.fromstring(pool.XMLDesc(0)), pool.info()
        if tree.get("type") in ("iscsi", "iscsi-direct", "scsi", "disk", "mpath") or not capacity:
            continue  # its volumes are as large as they are
        sizes, under = {}, set()
        for volume in pool.listAllVolumes():
            path = volume.path()
            if path.lower().endswith(".iso"):
                continue
            _type, most, now = volume.info()
            sizes[path] = max(most, now)
            under.add(etree.fromstring(volume.XMLDesc(0)).findtext("backingStore/path"))
        if not sizes:
            continue
        server, folder = tree.find("source/host"), tree.find("source/dir")
        where = f"{server.get('name')}:{folder.get('path') if folder is not None else tree.findtext('source/name')}" if server is not None else host.name
        found.append({"name": name, "where": where, "capacity": capacity, "used": used, "promised": sum(size for path, size in sizes.items() if path not in under)})
    return found


def look(cluster):
    """Keeps what the storage pools of the cluster have promised, and what does not add up."""
    from .focus import members as of

    hosts = [host for host in of(cluster) if host.status is True]

    def one(host):
        try:
            return _volumes(host)
        except libvirtError:
            return []
        finally:
            close_old_connections()

    pools = {}
    with ThreadPoolExecutor(4) as threads:
        for found in threads.map(one, hosts):
            for pool in found:
                pools.setdefault((pool["where"], pool["name"]), pool)  # one that hosts share counts once
    cluster.pool_seen = {"at": time.time(), "storage": sorted(pools.values(), key=lambda pool: (pool["name"], pool["where"]))}
    cluster.pool_seen["wrong"] = conflicts(cluster, of(cluster), gravest=True)
    Cluster.objects.filter(pk=cluster.pk).update(pool_seen=cluster.pool_seen)


def _work(cluster):
    try:
        look(cluster)
    except Exception:
        logger.exception("the resource pool of a cluster could not be read")
        Cluster.objects.filter(pk=cluster.pk).update(pool_seen={**cluster.pool_seen, "at": time.time()})
    finally:
        close_old_connections()


def run():
    """The worker's periodic task: the cluster that was read longest ago, in a thread of its own as a host may take long to answer."""
    global _running
    if _running and _running.is_alive():
        return
    due = [cluster for cluster in Cluster.objects.all() if time.time() - cluster.pool_seen.get("at", 0) > EVERY]
    if due:
        _running = threading.Thread(target=_work, args=(min(due, key=lambda cluster: cluster.pool_seen.get("at", 0)),), name="resource-pool", daemon=True)
        _running.start()


def failing():
    """For the Health page: [{cluster, wrong: messages}] of clusters that gave away more than they have."""
    return [{"cluster": cluster, "wrong": wrong, "url": address(cluster)}
            for cluster in Cluster.objects.order_by("name") if (wrong := cluster.pool_seen.get("wrong"))]


def address(cluster):
    return reverse("resources") + "?" + urlencode({"site": cluster.datacenter, "customer": cluster.customer, "cluster": cluster.name})



@never_cache
@superuser_only
@require_GET
def page(request):
    from . import availability, focus

    navigation, cluster = availability._cluster(request)
    members = focus.members(cluster)
    found = account(cluster, members)
    storage = [{**pool, "share": min(100, _part(pool["used"], pool["capacity"])), "promise": min(100, _part(pool["promised"], pool["capacity"])) - min(100, _part(pool["used"], pool["capacity"])),
                "over": max(0, pool["promised"] - pool["capacity"])} for pool in cluster.pool_seen.get("storage", ())]
    for pool in storage:
        pool["promise"] = max(0, pool["promise"])
    return render(request, "computes/pool.html", {
        **navigation, **found, "cluster": cluster, "account": cluster.account, "mode": next(row for row in MODES if row[0] == cluster.account["mode"]), "strict": cluster.account["mode"] != TELL,
        "counts_off": cluster.account["mode"] == ALL, "wrong": [words(one) for one in conflicts(cluster, members, found)], "storage": storage,
        "storage_at": timezone.datetime.fromtimestamp(cluster.pool_seen["at"], timezone.get_current_timezone()) if cluster.pool_seen.get("storage") else None})


@never_cache
@superuser_only
@require_http_methods(["GET", "POST"])
def settings(request, pk):
    cluster = get_object_or_404(Cluster, pk=pk)
    if request.method == "POST":
        mode, own, cpu = request.POST.get("mode"), request.POST.get("own", ""), request.POST.get("cpu", "").replace(",", ".")
        try:
            asked = {"mode": mode, "own": int(own[:6]), "cpu": round(float(cpu[:6] or 0), 1)}
            if mode not in {row[0] for row in MODES} or not 1 <= asked["own"] <= 1024 or not 0 <= asked["cpu"] <= 100:
                raise ValueError
        except ValueError:
            messages.error(request, _("Give the hosts 1 to 1024 GiB, and 0 to 100 vCPUs for each processor."))
            return redirect(same_origin_referer(request, request.path))
        with audit(request, None, f"Cluster {cluster}", f"resource pool: {mode}, {asked['own']} GiB for each host, {asked['cpu']:g} vCPUs a CPU"):
            Cluster.objects.filter(pk=cluster.pk).update(pool=asked)
        messages.success(request, _("Saved."))
        return redirect(address(cluster))
    return render(request, "computes/pool_settings.html", {"cluster": cluster, "modes": MODES, "account": cluster.account})


