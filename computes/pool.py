"""The resource pool of a cluster: one account of its memory, processors and storage, from which all is taken: the VMs, those that are off too, what its
redundancy groups keep free (computes.spare) and what is left to the hosts. As the cluster says (Cluster.account), the panel only tells when more is given
away than there is, or refuses it, whatever would take it: a VM that is made, cloned, imported, restored, started, moved or given more."""
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import close_old_connections, transaction
from django.db.models import Count, OuterRef, Q, Subquery
from django.http import Http404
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

from accounts.rights import in_vm_group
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
NEARLY = 90  # percent of its share that a VM group has: soon it gets nothing more
KEPT = 180  # days of what was taken, for when it will be full
_running = None


def size_of(xml):
    """(KiB, vCPUs) that a definition asks for at most."""
    from .spare import memory

    try:
        return memory(xml), int(etree.fromstring(xml).findtext("vcpu") or 0)
    except (etree.Error, ValueError):
        return 0, 0


_job = ContextVar("resource pool: the job that asks", default=None)
MAKING = ("instance.create", "instance.import", "instance.clone", "backup.restore")


@contextmanager
def of_job(op):
    """What is asked inside is asked by the job that makes a VM: only those asked for before it count beside it, and not itself."""
    token = _job.set(op)
    try:
        yield
    finally:
        _job.reset(token)


def coming():
    """[{uuid, compute, size: (KiB, vCPUs), group, redundant}] of the VMs that jobs are to make or make now, and of those just made whose settings were not read
    yet: two that are asked for at the same moment both count."""
    from instances.models import Instance
    from operations.models import Operation

    mine, found = _job.get(), []
    rows = Operation.objects.filter(kind__in=MAKING).filter(Q(state__in=(*Operation.ACTIVE, Operation.UNCERTAIN)) | Q(state=Operation.SUCCEEDED, finished_at__gt=timezone.now() - timezone.timedelta(days=1)))
    if mine:
        rows = rows.exclude(pk=mine.pk).filter(Q(created_at__lte=mine.created_at) | Q(kind="backup.restore"))  # a restore is known only once it was let in
    rows = [op for op in rows.only("intent", "params", "state") if op.intent.get("takes")]
    if not rows:
        return found
    there = dict(Instance.objects.filter(uuid__in=[op.intent["uuid"] for op in rows]).annotate(read=Count("saved_configs")).values_list("uuid", "read"))
    for op in rows:
        uuid, params = op.intent["uuid"], {**op.params.get("fields", {}), **op.params}
        if there.get(uuid) or op.state == Operation.SUCCEEDED and uuid not in there:
            continue  # counted by itself, or gone again
        found.append({"uuid": uuid, "compute": op.intent["compute"], "size": tuple(op.intent["takes"]), "group": params.get("vm_group") or "", "redundant": params.get("redundant") or "", "disks": op.intent.get("disks") or {}})
    return found


def load(hosts):
    """{host: {size: KiB, cpus, on: {uuid: (KiB, vCPUs)}, off: the same of those that are off}}, without a host that does not answer."""
    from instances.models import Instance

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
    off = {key: (pk, uuid) for key, pk, uuid in Instance.objects.filter(compute__in=found, is_template=False).values_list("pk", "compute", "uuid") if uuid not in found[pk]["on"]}
    for key, size in saved_sizes(off).items():
        found[off[key][0]]["off"][off[key][1]] = size
    for vm in coming():
        if vm["compute"] in found and vm["uuid"] not in found[vm["compute"]]["on"]:
            found[vm["compute"]]["off"].setdefault(vm["uuid"], vm["size"])
    return found


def _taken(row, mode, but="", at=0):
    """What VMs take of a host, memory (at 0) or vCPUs (1), without the VM but."""
    return sum(size[at] for uuid, size in (row["on"] | (row["off"] if mode == ALL else {})).items() if uuid != but)


@transaction.atomic
def refuse(host, uuid, need, cpus=0, leaving=False):
    """Refuses a VM (uuid; "": a new one) of that memory (KiB) and so many vCPUs on the host when the pool does not have them there. What it has already is its own. leaving: it
    comes from a host in maintenance for a while, so only the VMs that are on count."""
    from .spare import PROMISED, promised

    cluster = Cluster.of(host)
    if cluster is None or cluster.account["mode"] == TELL:
        return
    cluster = Cluster.objects.select_for_update().get(pk=cluster.pk)
    account, row = cluster.account | ({"mode": RUNNING} if leaving else {}), load([host]).get(host.pk)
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
    refuse_share(cluster, instance.vm_group, instance.uuid, kib, cpus)
    if cluster and (cluster.account["mode"] == ALL or cluster.account["mode"] == RUNNING and instance.proxy.instance.isActive()):
        refuse(instance.compute, instance.uuid, kib, cpus)


def for_plans(hosts, instances, room, leaving=False):
    """The room of read_fleet as the pools of the hosts' clusters have it, where they refuse: what is planned must not be refused. instances: with their info."""
    from .balance import Room

    found, clusters = Room(room), {pk: Cluster.of(host) for pk, host in hosts.items()}
    strict = {pk for pk, cluster in clusters.items() if cluster and cluster.account["mode"] != TELL}
    off, vcpus = dict.fromkeys(strict, 0), dict.fromkeys(strict, 0)
    counted = {pk for pk in strict if clusters[pk].account["mode"] == ALL} if not leaving else set()
    sizes = saved_sizes([vm.pk for vm in instances if vm.compute_id in counted and vm.info and vm.info[0] == 5 and not vm.is_template])
    for vm in instances:
        if vm.compute_id in strict and vm.info and vm.info[0] != 5:
            vcpus[vm.compute_id] += vm.info[3]
        elif vm.pk in sizes:
            off[vm.compute_id] += sizes[vm.pk][0]
            vcpus[vm.compute_id] += sizes[vm.pk][1]
    for pk in strict:
        account = clusters[pk].account
        found[pk] -= (account["own"] << 20) + off[pk]
        if account["cpu"]:
            found.cores[pk] = int(hosts[pk].shown_capacity["cpus"] * account["cpu"]) - vcpus[pk]
    return found


def saved_sizes(keys):
    """{VM: (KiB, vCPUs)} as their saved settings ask for."""
    from instances.models import Instance, SavedConfig

    newest = SavedConfig.objects.filter(instance=OuterRef("pk")).values("xml")[:1]
    return {pk: size_of(xml) for pk, xml in Instance.objects.filter(pk__in=keys).annotate(saved=Subquery(newest)).values_list("pk", "saved") if xml}


# -- the share of a VM group -------------------------------------------------

def _within(group, path):
    return group == path or group.startswith(path + " / ")


def shares(cluster, but=""):
    """{path: {memory: KiB, cpus, most: KiB or 0, most_cpus, vms}} of the VM groups that have a share: what their VMs, on or off, and those of the groups in them have."""
    from instances.models import Instance

    if not cluster.shares:
        return {}
    from .focus import members

    vms = [(pk, group) for pk, group, uuid in Instance.objects.filter(compute__in=members(cluster), is_template=False).exclude(vm_group="").values_list("pk", "vm_group", "uuid") if uuid != but or not but]
    sizes, found, hosts = saved_sizes([pk for pk, _group in vms]), {}, {host.pk for host in members(cluster)}
    for vm in coming():
        if vm["compute"] in hosts and vm["group"] and vm["uuid"] != but:
            vms.append((vm["uuid"], vm["group"]))
            sizes[vm["uuid"]] = vm["size"]
    for path, share in sorted(cluster.shares.items()):
        mine = [sizes.get(pk, (0, 0)) for pk, group in vms if _within(group, path)]
        found[path] = {"memory": sum(size[0] for size in mine), "cpus": sum(size[1] for size in mine), "vms": len(mine), "most": int(share.get("memory", 0) * 2**20), "most_cpus": share.get("cpus", 0)}
    return found


def refuse_share(cluster, group, uuid, need, cpus=0):
    """Refuses a VM of that memory (KiB) and so many vCPUs in the VM group when that, or one it is in, would have more than its share."""
    for path, share in (shares(cluster, uuid) if cluster and group else {}).items():
        if not _within(group, path):
            continue
        if share["most"] and need and share["memory"] + need > share["most"]:
            raise util.OperationError(gettext_noop("The VM group %(group)s may have %(most)s GiB of memory in %(cluster)s and has %(left)s GiB left: the VM takes %(need)s GiB."),
                                      group=path, cluster=cluster.name, most=_gib(share["most"]), left=_gib(max(0, share["most"] - share["memory"])), need=_gib(need))
        if share["most_cpus"] and cpus and share["cpus"] + cpus > share["most_cpus"]:
            raise util.OperationError(gettext_noop("The VM group %(group)s may have %(most)s vCPUs in %(cluster)s and has %(left)s left: the VM takes %(need)s."),
                                      group=path, cluster=cluster.name, most=share["most_cpus"], left=max(0, share["most_cpus"] - share["cpus"]), need=cpus)


def _exceeded(found):
    return {path for path, share in found.items() if share["most"] and share["memory"] > share["most"] or share["most_cpus"] and share["cpus"] > share["most_cpus"]}


@contextmanager
def sharing(vms):
    """VMs that are put in another VM group inside must not give that more than its share: else all of it is undone and OperationError tells why."""
    clusters = {cluster for host in {vm.compute for vm in vms} if (cluster := Cluster.of(host)) and cluster.shares}
    before = {cluster: _exceeded(shares(cluster)) for cluster in clusters}
    with transaction.atomic():
        yield
        for cluster, had in before.items():
            if new := sorted(_exceeded(shares(cluster)) - had):
                raise util.OperationError(gettext_noop("These VM groups would have more than their share of %(cluster)s: %(names)s"), cluster=cluster.name, names=", ".join(new))


def rename_share(cluster, old, new):
    """A VM group has another name, or none any more (None)."""
    found = {(new + path[len(old):] if _within(path, old) else path): share for path, share in cluster.shares.items() if new is not None or not _within(path, old)}
    if found != cluster.shares:
        Cluster.objects.filter(pk=cluster.pk).update(shares=found)
        cluster.shares = found


# -- storage -----------------------------------------------------------------

def refuse_disks(host, asked):
    """asked: {storage pool: bytes of the new disks, or that disks get more}. Refuses them where the disks of a pool could then grow to more than the cluster allows."""
    from .focus import members

    cluster = Cluster.of(host)
    percent = cluster.account["disk"] if cluster else 0
    asked = {name: size for name, size in asked.items() if size > 0}
    if not percent or not asked or host.status is not True:
        return
    making, others = coming(), {one.pk for one in members(cluster)}
    for pool in _volumes(host, asked):
        most, there, shared = pool["capacity"] * percent / 100, set(pool.get("files", ())), pool["where"] != host.name
        for vm in making:  # asked for a moment ago; a disk that is made already is in the pool
            if vm["compute"] == host.pk or shared and vm["compute"] in others:
                pool["promised"] += sum(size for name, size in vm["disks"].get(pool["name"], {}).items() if not there & {name + kind for kind in ("", ".img", ".qcow", ".qcow2")})
        if pool["promised"] + asked[pool["name"]] > most:
            raise util.OperationError(gettext_noop("The disks of storage pool %(pool)s may grow to %(percent)s %% of what it holds, and that leaves %(left)s GiB: the new ones take %(need)s GiB."),
                                      pool=pool["name"], percent=percent, left=max(0, int((most - pool["promised"]) / 2**30)), need=round(asked[pool["name"]] / 2**30, 1))


def _part(value, whole):
    return round(100 * max(0, value) / whole, 2) if whole else 0


def account(cluster, members):
    """{rows: [{host, memory: {size, own, on, off, kept, free, over}, cpus: {limit, on, off, free, over}, stands, away}], total: the same of the hosts that VMs run on,
    silent: hosts that do not answer}. Memory in KiB."""
    from . import spare
    from .failover import groups_of
    from .redundancy import standing_by

    say_, found, waiting, rows = cluster.account, load(members), standing_by(cluster), []
    kept, together = {}, {}
    for hosts in spare.rooms(cluster, members):
        if len(hosts) > 1 and all(host.pk in found and not host.maintenance for host in hosts):
            taken = {host.pk: found[host.pk]["size"] for host in hosts}, {host.pk: {uuid: size[0] for uuid, size in (found[host.pk]["on"] | (found[host.pk]["off"] if say_["mode"] == ALL else {})).items()} for host in hosts}
            rules = spare.Rules(hosts)
            for host in hosts:
                free = max(0, taken[0][host.pk] - rules.keep - sum(taken[1][host.pk].values()))
                kept[host.pk] = free - spare.largest(taken, rules, host.pk)
            # in the sum one after another: what fills one host is no room for the VMs of the next any more
            for host in hosts:
                if host.pk in waiting:
                    continue
                free = max(0, taken[0][host.pk] - rules.keep - sum(taken[1][host.pk].values()))
                most = spare.largest(taken, rules, host.pk)
                together[host.pk] = free - most
                rules.put([f"filled-{host.pk}"], None)
                taken[1][host.pk][f"filled-{host.pk}"] = most
    for host in members:
        if host.pk not in found:
            continue
        row = found[host.pk]
        own = say_["own"] << 20
        on, off = sum(size[0] for size in row["on"].values()), sum(size[0] for size in row["off"].values())
        counted = on + (off if say_["mode"] == ALL else 0)
        left = row["size"] - own - counted
        limit = int(row["cpus"] * say_["cpu"])
        on_cpus, off_cpus = sum(size[1] for size in row["on"].values()), sum(size[1] for size in row["off"].values())
        counted_cpus = on_cpus + (off_cpus if say_["mode"] == ALL else 0)
        rows.append({"host": host, "group": ", ".join(group["name"] for group in groups_of(cluster, host.pk)), "stands": host.pk in waiting, "away": bool(host.maintenance), "vms": len(row["on"]), "resting": len(row["off"]),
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
    from .failover import hosts_in, key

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
    # those that keep room do so together
    kept = [(pks, keys, ", ".join(group["name"] for group in cluster.redundancy if key(group) in keys)) for pks, keys in spare.teams(cluster)]
    for pks, keys, name in [*kept, *((hosts_in(group), {key(group)}, group["name"]) for group in cluster.redundancy if not group.get("room"))]:
        hosts = [by_pk[pk] for pk in sorted(pks) if pk in by_pk]
        if len(hosts) < 2 or any(host.maintenance for host in hosts):
            continue
        if short := spare.lacking(hosts, groups=keys):
            names = ", ".join(host.name for host in short)
            told.append(say(gettext_noop("%(group)s: the redundant VMs of these hosts do not all fit on the others if one is lost: %(hosts)s"), group=name, hosts=names))
    for path, share in shares(cluster).items():
        if share["most"] and share["memory"] > share["most"] or share["most_cpus"] and share["cpus"] > share["most_cpus"]:
            told.append(say(gettext_noop("The VM group %(group)s has more than its share"), group=path))
    for pool in cluster.pool_seen.get("storage", ()):
        if pool["promised"] > pool["capacity"] * max(100, cluster.account["disk"]) / 100:
            told.append(say(gettext_noop("Storage pool %(pool)s: its disks may grow to %(over)s GiB more than it holds"), pool=pool["name"], over=round((pool["promised"] - pool["capacity"]) / 2**30)))
    return told


def _volumes(host, names=None):
    """[{name, where, capacity, used, promised}] in bytes, of the host's active pools that VMs' disks are in; promised: what these may grow to. names: only of these, with or without disks."""
    from storages.models import managed_pool
    from vmbackups.models import BackupTargetPool

    found, backup = [], set(BackupTargetPool.objects.filter(compute=host).values_list("pool", flat=True))
    for pool in host.connection.listAllStoragePools(2):  # the active ones
        name = pool.name()
        if names is not None and name not in names or name in backup or names is None and managed_pool(host, name):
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
        if not sizes and names is None:
            continue
        server, folder = tree.find("source/host"), tree.find("source/dir")
        where = f"{server.get('name')}:{folder.get('path') if folder is not None else tree.findtext('source/name')}" if server is not None else host.name
        found.append({"name": name, "where": where, "capacity": capacity, "used": used, "promised": sum(size for path, size in sizes.items() if path not in under), **({"files": [os.path.basename(path) for path in sizes]} if names else {})})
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
    members = of(cluster)
    found, days = account(cluster, members), dict(cluster.pool_seen.get("days", {}))
    cluster.pool_seen = {"at": time.time(), "storage": sorted(pools.values(), key=lambda pool: (pool["name"], pool["where"])), "wrong": conflicts(cluster, members, found, gravest=True)}
    if found["total"] and not found["silent"]:
        memory, cpus = found["total"]["memory"], found["total"]["cpus"]
        cluster.pool_seen.update(free=memory["free"], size=memory["size"])
        days[timezone.localdate().isoformat()] = [memory["size"] - memory["free"], memory["size"], cpus["limit"] - cpus["free"] if cpus["limit"] else 0, cpus["limit"]]
    cluster.pool_seen["days"] = dict(sorted(days.items())[-KEPT:])
    Cluster.objects.filter(pk=cluster.pk).update(pool_seen=cluster.pool_seen)


def ahead(cluster):
    """{memory, cpus: {left: days until it is full, full: that day, known: whether there are enough days, grows, watched}}, as the last weeks went. Days on which the
    hosts had another size do not count."""
    from instances.forecast import line

    days, found, today = cluster.pool_seen.get("days", {}), {}, timezone.localdate()
    for at, name in ((0, "memory"), (2, "cpus")):
        rows = [(timezone.datetime.fromisoformat(day).date(), row[at], row[at + 1]) for day, row in sorted(days.items())]
        rows = [row for row in rows if rows and row[2] == rows[-1][2]]
        way = line([(day.toordinal(), taken) for day, taken, _most in rows]) if rows and rows[-1][2] else None
        left = way and way.reaches(rows[-1][2], today.toordinal(), rows[-1][2] / 10**5)
        found[name] = {"known": way is not None, "watched": len(rows), "left": left, "full": today + timezone.timedelta(days=left) if left is not None else None}
    return found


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


def left_for(host, path):
    """[(VM group, bytes of memory, vCPUs)] that the shares leave to a VM in the group of that path; None where a share has no such limit."""
    cluster = Cluster.of(host) if path else None
    return [(group, max(0, share["most"] - share["memory"]) * 1024 if share["most"] else None, max(0, share["most_cpus"] - share["cpus"]) if share["most_cpus"] else None)
            for group, share in (shares(cluster).items() if cluster and cluster.shares else ()) if in_vm_group(path, group)]


def nearly():
    """For the Health page: [{cluster, group, percent, url}] of the VM groups that have NEARLY percent of their share or more."""
    rows = []
    for cluster in Cluster.objects.exclude(shares={}).order_by("name"):
        for path, share in shares(cluster).items():
            percent = max(100 * share["memory"] // share["most"] if share["most"] else 0, 100 * share["cpus"] // share["most_cpus"] if share["most_cpus"] else 0)
            if percent >= NEARLY:
                rows.append({"cluster": cluster, "group": path, "percent": percent, "url": address(cluster) + "#shares"})
    return rows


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
    from instances import forecast

    going = {row["name"]: row for row in forecast.pools(members)}
    for pool in storage:
        pool.update(promise=max(0, pool["promise"]), going=going.get(pool["name"]))
    had = shares(cluster)
    over = _exceeded(had)
    return render(request, "computes/pool.html", {
        **navigation, **found, "cluster": cluster, "account": cluster.account, "mode": next(row for row in MODES if row[0] == cluster.account["mode"]), "strict": cluster.account["mode"] != TELL,
        "counts_off": cluster.account["mode"] == ALL, "ahead": ahead(cluster),
        "shares": [(path, {**share, "left": share["most"] - share["memory"], "over": path in over, "share": min(100, _part(share["memory"], share["most"])), "cpu_share": min(100, _part(share["cpus"], share["most_cpus"]))})
                   for path, share in had.items()], "wrong": [words(one) for one in conflicts(cluster, members, found)], "storage": storage,
        "storage_at": timezone.datetime.fromtimestamp(cluster.pool_seen["at"], timezone.get_current_timezone()) if cluster.pool_seen.get("storage") else None})


def wanted(data):
    """What a form chose of Cluster.account; raises ValidationError."""
    try:
        found = {"mode": data.get("pool_mode"), "own": int(data.get("pool_own", "")[:6]), "cpu": round(float(data.get("pool_cpu", "").replace(",", ".")[:6] or 0), 1), "disk": int(data.get("pool_disk", "")[:6] or 0)}
    except ValueError:
        found = {"mode": None}
    if found["mode"] not in {row[0] for row in MODES} or not 1 <= found["own"] <= 1024 or not 0 <= found["cpu"] <= 100 or found["disk"] and not 50 <= found["disk"] <= 1000:
        raise ValidationError(_("Give the hosts 1 to 1024 GiB, 0 to 100 vCPUs for each processor, and disks 50 to 1000 percent of a storage pool, or 0."))
    return found


@never_cache
@superuser_only
@require_http_methods(["GET", "POST"])
def share(request, pk):
    """How much of the cluster a VM group may have."""
    from instances.setup import paths

    from .focus import members

    cluster = get_object_or_404(Cluster, pk=pk)
    hosts = members(cluster)
    known = paths(hosts[0]) if hosts else []
    path = getattr(request, request.method).get("group", "")
    if request.method == "POST":
        memory, cpus = request.POST.get("memory", "").replace(",", ".")[:8] or "0", request.POST.get("cpus", "")[:6] or "0"
        try:
            asked = {"memory": round(float(memory), 1), "cpus": int(cpus)}
            if path not in known and path not in cluster.shares or min(asked.values()) < 0 or asked["memory"] > 2**20:
                raise ValueError
        except ValueError:
            messages.error(request, _("Choose a VM group, and how much it may have."))
            return redirect(same_origin_referer(request, request.path))
        found = {key: value for key, value in cluster.shares.items() if key != path}
        if "delete" not in request.POST and any(asked.values()):
            found[path] = asked
        with audit(request, None, f"Cluster {cluster}", f"share of the VM group {path}: " + (f"{asked['memory']:g} GiB, {asked['cpus']} vCPUs, 0: any" if path in found else "none")):
            Cluster.objects.filter(pk=cluster.pk).update(shares=found)
        cluster.shares = found
        if path in _exceeded(shares(cluster)):
            messages.warning(request, _("Saved. The VM group has more than that already: it gets nothing more until it has less."))
        else:
            messages.success(request, _("Saved."))
        return redirect(address(cluster) + "#shares")
    return render(request, "computes/pool_share.html", {"cluster": cluster, "paths": [*known, *(one for one in cluster.shares if one not in known)], "group": path, "share": cluster.shares.get(path)})


PARTS = {"on": gettext_lazy("VMs that are on"), "off": gettext_lazy("VMs that are off"), "kept": gettext_lazy("Kept for redundancy")}


@never_cache
@superuser_only
@require_GET
def vms(request, pk, part):
    """Which VMs a number of the account is made of, the largest first."""
    from instances.models import Instance

    from . import focus

    cluster = get_object_or_404(Cluster, pk=pk)
    if part not in PARTS:
        raise Http404
    hosts = focus.members(cluster)
    found, rows = load(hosts), []
    answers = focus.answers(hosts, cluster) if part == "kept" else {}
    for vm in Instance.objects.filter(compute__in=found, is_template=False).select_related("compute"):
        there = found[vm.compute_id]
        vm.on = vm.uuid in there["on"]
        vm.size = there["on"].get(vm.uuid) or there["off"].get(vm.uuid)
        if vm.size and (vm.pk in answers and answers[vm.pk].on if part == "kept" else vm.on == (part == "on")):
            rows.append(vm)
    by_host = {}
    for vm in rows:
        by_host.setdefault(vm.compute, []).append(vm)
    return render(request, "computes/pool_vms.html", {"cluster": cluster, "title": PARTS[part], "part": part, "rows": sorted(rows, key=lambda vm: (-vm.size[0], vm.name)),
                                                      "memory": sum(vm.size[0] for vm in rows), "cpus": sum(vm.size[1] for vm in rows),
                                                      "lost": sorted(((host, len(there), sum(vm.size[0] for vm in there)) for host, there in by_host.items()), key=lambda row: row[0].name)})


@never_cache
@superuser_only
@require_http_methods(["GET", "POST"])
def settings(request, pk):
    cluster = get_object_or_404(Cluster, pk=pk)
    if request.method == "POST":
        try:
            asked = wanted(request.POST)
        except ValidationError as error:
            messages.error(request, " ".join(error.messages))
            return redirect(same_origin_referer(request, request.path))
        with audit(request, None, f"Cluster {cluster}", f"resource pool: {asked['mode']}, {asked['own']} GiB for each host, {asked['cpu']:g} vCPUs a CPU, disks to {asked['disk']} %"):
            Cluster.objects.filter(pk=cluster.pk).update(pool=asked)
        messages.success(request, _("Saved."))
        return redirect(address(cluster))
    return render(request, "computes/pool_settings.html", {"cluster": cluster, "modes": MODES, "account": cluster.account})


