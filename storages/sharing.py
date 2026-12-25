"""Cluster discovery is read-only on the hypervisors. Only explicit jobs write probes."""
import hashlib
import json
import secrets
from uuid import uuid4

from django.utils import timezone
from django.utils.translation import gettext_noop, gettext as _
from libvirt import libvirtError
from vrtManager.storage import FILE_POOL_TYPES, wvmStorages
from vrtManager.util import OperationError

from .forms import AddStgPool
from .models import PoolSharing


def connect(host):
    return wvmStorages(host.hostname, host.login, host.password, host.type)


def signature(pool):
    return [pool["type"], pool["path"], pool.get("source_id")]


def evidence(hosts, pools):
    return {str(host.pk): [host.hostname, pool.get("pool_uuid"), signature(pool)]
            for host, pool in zip(hosts, pools) if pool}


def matching(pools):
    return bool(pools and all(p and p["status"] and not p.get("refresh_failed") and signature(p) == signature(pools[0]) for p in pools))


def discover(cluster, hosts):
    from vmbackups.models import BackupTargetPool
    from .models import ClusterStorage

    settings = ClusterStorage.objects.filter(cluster=cluster).first()
    mappings = BackupTargetPool.objects.filter(compute__in=hosts)
    if settings and settings.backup_id:
        mappings = BackupTargetPool.objects.filter(target_id=settings.backup_id)
    backup_names = set(mappings.values_list("pool", flat=True))
    backup_ids = {(r.compute_id, r.pool): r.pool_uuid for r in mappings}
    media_names = {settings.media} if settings and settings.media else {h.iso_pool for h in hosts if h.iso_pool != "iso"}
    records = {r.name: r for r in PoolSharing.objects.filter(cluster=cluster)}
    inventories, offline = [], []
    for host in hosts:
        try:
            inventories.append({p["name"]: p for p in connect(host).get_storages_info(tolerate_errors=True, measure=not host.works_on_disks)})
        except libvirtError:
            offline.append(host)
            inventories.append({})
    rows, candidates = [], []
    names = set(records).union(backup_names, media_names, *inventories)
    for name in sorted(names):
        record = records.get(name)
        role = name in backup_names or name in media_names
        if record and record.mode == "local" and not role:
            continue
        pools = [inv.get(name) for inv in inventories]
        first = next((p for p in pools if p), None)
        ready = len(hosts) > 1 and matching(pools)
        current = evidence(hosts, pools)
        verified = bool(ready and record and record.checked and record.evidence == current)
        network = (len(hosts) > 1 and first and first["type"] in ("netfs", "rbd")
                   and first.get("source_id") and all(p and signature(p) == signature(first) for p in pools))
        if network and not record:
            record = PoolSharing.objects.get_or_create(cluster=cluster, name=name, defaults={"evidence": current})[0]
        known = role or network or (record and (record.mode == "shared" or record.evidence))
        probe = ready and first["type"] in FILE_POOL_TYPES and not any(h.read_only for h in hosts)
        row = dict(name=name, pool=first, verified=verified, checked=record.checked if verified else None,
                   probe=probe, is_backup=name in backup_names, is_media=name in media_names)
        if not known:
            if probe:
                candidates.append(row)
            continue
        expected = record.evidence if record else {}
        views = {(p.get("size"), p.get("contents")) for p in pools if p and p["status"] and p["type"] in FILE_POOL_TYPES}
        cells = []
        for host, pool in zip(hosts, pools):
            key = str(host.pk)
            issue = ""
            if host in offline:
                issue = _("Host unreachable")
            elif not pool:
                issue = _("Missing pool")
            elif pool.get("unreadable"):
                issue = _("Cannot read pool")
            elif not pool["status"]:
                issue = _("Stopped")
            elif pool.get("refresh_failed"):
                issue = _("Refresh failed · check mount")
            elif key in expected and expected[key] != current[key]:
                issue = _("Pool changed")
            elif not expected and signature(first) != signature(pool):
                issue = _("Different source")
            elif record and key in record.evidence.get("failed", []):
                issue = _("Shared file not accessible")
            elif len(views) > 1:
                issue = _("Contents differ · check mount")
            elif name in backup_names and (host.pk, name) not in backup_ids:
                issue = _("Backup mapping missing")
            elif name in backup_names and backup_ids[host.pk, name] != pool.get("pool_uuid"):
                issue = _("Backup pool replaced")
            elif name in media_names and host.iso_pool != name:
                issue = _("Media mapping missing")
            cells.append((host, pool, issue))
        healthy = ready and not any(issue for host, pool, issue in cells)
        shared = bool(healthy and (verified or network))
        # what is wrong with the pool as a whole; what is with one host is told in its column
        row["note"] = _("Another host is needed to verify sharing") if len(hosts) == 1 else _("Verify the shared mount") if healthy and not shared else ""
        changed = any(key in expected and expected[key] != value for key, value in current.items())
        row.update(cells=cells, shared=shared, healthy=healthy,
                   eligible=bool(ready and not changed and not expected.get("failed") and (network or verified) and len(views) <= 1 and
                                 first["type"] in ("dir", "netfs") and len(name) <= 128))
        if not offline and record and record.mode != "local":
            row["repair"] = repair_plan(hosts, pools, expected)
        rows.append(row)
    local = [r.name for r in records.values() if r.mode == "local" and r.name in names]
    return dict(rows=rows, candidates=candidates, offline=offline, local=local,
                backup_names=sorted(backup_names), media_names=sorted(media_names))


def repair_plan(hosts, pools, expected):
    """Only restore a previously observed definition. Never guess a mount from a name."""
    if not expected or expected.get("failed"):
        return
    current = evidence(hosts, pools)
    existing = [p for p in pools if p]
    if not existing or any(p.get("unreadable") or p.get("refresh_failed") for p in existing):
        return
    first = existing[0]
    if any(signature(p) != signature(first) for p in existing):
        return
    if any(expected.get(key) != value or not value[1] for key, value in current.items()):
        return
    missing = [h for h, p in zip(hosts, pools) if not p]
    stopped = [h for h, p in zip(hosts, pools) if p and not p["status"]]
    if not (missing or stopped):
        return
    data = {"name": first["name"], "stg_type": first["type"], "target": first["path"]}
    if missing:
        if any(str(h.pk) in expected and (expected[str(h.pk)][0] != h.hostname
                                         or expected[str(h.pk)][2] != signature(first)) for h in missing):
            return
        if not any(p["status"] for p in existing):
            return
        if first["type"] == "netfs":
            source = first.get("source_id")
            if not source or len(source[0]) != 1 or source[0][0][1] or source[2] != "nfs":
                return
            data.update(netfs_host=source[0][0][0], source=source[1], source_format="nfs")
        elif first["type"] != "dir":
            return
        if not AddStgPool(data).is_valid():
            return
    snapshot = sorted((h.pk, h.hostname, h.name, current.get(str(h.pk)), bool(p and p["status"]))
                      for h, p in zip(hosts, pools))
    revision = hashlib.sha256(json.dumps([snapshot, expected], sort_keys=True).encode()).hexdigest()
    return dict(missing=missing, stopped=stopped, config=data, revision=revision)


def verify_marker(connections, name, failed):
    marker = "molnheim-check-" + uuid4().hex
    data = secrets.token_hex(32).encode()
    writer = connections[0]
    volume = writer.upload_volume(writer.get_storage(name), marker, data)
    try:
        for i, reader in enumerate(connections[1:], 1):
            try:
                pool = reader.get_storage(name)
                pool.refresh(0)
                found = reader._find_volume(pool, marker)
                if found is None or found.info()[1] != len(data) or reader.download_volume(found) != data:
                    failed.append(i)
            except libvirtError:
                failed.append(i)
        if failed:
            raise OperationError(gettext_noop("Shared file not visible on %(host)s. Check the mounts."),
                                 host=", ".join(str(connections[i].host) for i in failed))
    finally:
        volume.delete(0)


def check_access(cluster, hosts, connections, name):
    failed = []
    try:
        verify_marker(connections, name, failed)
    except libvirtError:
        ids = [str(hosts[i].pk) for i in failed or [0]]
        record, _ = PoolSharing.objects.get_or_create(cluster=cluster, name=name)
        record.checked = None
        record.evidence = {**record.evidence, "failed": ids}
        record.save(update_fields=["checked", "evidence"])
        raise


def compatible(pool, data):
    kind = data["stg_type"]
    if pool["type"] != kind or not pool["status"]:
        return False
    if kind == "rbd":
        return pool["source_id"] == [[[data["ceph_host"].lower(), "6789"]], data["ceph_pool"], None]
    if pool["path"] != data["target"]:
        return False
    return kind == "dir" or pool["source_id"] == [[[data["netfs_host"].lower(), ""]], data["source"],
                                                  data["source_format"] or "auto"]


def configure(cluster, hosts, params, ctx):
    name, data = params["name"], params["config"]
    repairing = params["mode"] == "repair"
    inventories = []
    connections, missing = [], []
    for host in hosts:
        conn = connect(host)
        connections.append(conn)
        inventories.append(conn.get_storages_info())
    before = [next((p for p in pools if p["name"] == name), None) for pools in inventories]
    if repairing:
        original = PoolSharing.objects.filter(cluster=cluster, name=name).exclude(mode="local").first()
        plan = original and repair_plan(hosts, before, original.evidence)
        if not plan or plan["revision"] != data.get("revision") or params["role"]:
            raise OperationError(gettext_noop("Storage changed. Refresh the cluster and review the repair again."))
        data = plan["config"] if plan["missing"] else {}
    for host, conn, pools, pool in zip(hosts, connections, inventories, before):
        if pool:
            if repairing and not pool["status"]:
                continue
            if not pool["status"] or pool.get("refresh_failed") or (data and not compatible(pool, data)):
                raise OperationError(gettext_noop("Conflicting or inactive pool on %(host)s"), host=host.name)
        elif not data:
            raise OperationError(gettext_noop("Missing pool on %(host)s"), host=host.name)
        else:
            ids = [s["uuid"] for s in conn.get_secrets_info() if s["usage_type"] == "ceph"] if data["stg_type"] == "rbd" else []
            form = AddStgPool(dict(data, secret=data.get("ceph_uuid", "")), pools=pools, ceph_secrets=ids)
            if not form.is_valid() or data["stg_type"] not in ("dir", "netfs", "rbd"):
                raise OperationError(gettext_noop("Check pool settings on %(host)s: %(reason)s"),
                                     host=host.name, reason=form.errors.as_text())
            missing.append((host, conn))
    if params["role"]:
        assign(cluster, hosts, connections, name, params["role"], ctx)
        return
    from .models import managed_pool
    if params["mode"] == "local" and managed_pool(hosts[0], name):
        raise OperationError(gettext_noop("Choose a different cluster backup or media pool first."))
    ctx.record_intent()
    record, _ = PoolSharing.objects.get_or_create(cluster=cluster, name=name)
    if repairing:
        for host, conn in zip(hosts, connections):
            if host in plan["stopped"]:
                ctx.set_phase(f"{host.name} · {name}")
                target = conn.get_storage(name)
                if target.UUIDString() != original.evidence[str(host.pk)][1]:
                    raise OperationError(gettext_noop("Pool changed before it could be started."))
                target.create(0)
    else:
        record.mode = params["mode"]
        record.checked = None
        record.evidence = {}
        record.save()
    if record.mode == "local":
        return
    for host, conn in missing:
        ctx.set_phase(f"{host.name} · {name}")
        kind = data["stg_type"]
        if kind == "dir":
            conn.create_storage(kind, name, "", data["target"], existing=True)
        elif kind == "netfs":
            conn.create_storage_netfs(kind, name, data["netfs_host"], data["source"],
                                      data["source_format"] or "auto", data["target"])
        else:
            conn.create_storage_ceph(kind, name, data["ceph_pool"], data["ceph_host"],
                                     data["ceph_user"], data["ceph_uuid"])
    pools = [next((p for p in c.get_storages_info() if p["name"] == name), None) for c in connections]
    if not matching(pools):
        raise OperationError(gettext_noop("Pool definitions differ between hosts. Check the paths and sources."))
    current = evidence(hosts, pools)
    if repairing and any(current[key] != value for key, value in evidence(hosts, before).items()):
        raise OperationError(gettext_noop("Pool changed during repair. Check the shared storage."))
    if pools[0]["type"] in FILE_POOL_TYPES:
        ctx.set_phase(gettext_noop("Verifying shared storage"))
        check_access(cluster, hosts, connections, name)
        record.checked = timezone.now()
    elif pools[0]["type"] != "rbd" or not pools[0].get("source_id"):
        raise OperationError(gettext_noop("Cannot verify this storage type."))
    if repairing:
        restore_mappings(cluster, hosts, connections, name, current, original.evidence, plan["missing"])
    record.evidence = current
    record.save()


def restore_mappings(cluster, hosts, connections, name, current, previous, missing):
    """Repair only existing role assignments after the shared file probe succeeds."""
    from django.db import transaction
    from computes.models import Compute
    from vmbackups.models import BackupTargetPool
    from vrtManager.backup import target_pool
    from .models import ClusterStorage

    if not missing:
        return
    with transaction.atomic():
        settings = ClusterStorage.objects.select_for_update().filter(cluster=cluster).first()
        if not settings:
            return
        if settings.media == name:
            Compute.objects.filter(pk__in=[h.pk for h in missing]).update(iso_pool=name)
        if not settings.backup_id:
            return
        bindings = BackupTargetPool.objects.select_for_update().filter(target_id=settings.backup_id, pool=name)
        if not bindings.exists():
            return
        mapping = {binding.compute_id: binding for binding in bindings}
        for host, conn in zip(hosts, connections):
            binding = mapping.get(host.pk)
            old = previous.get(str(host.pk))
            if not binding or not old or old[0] != host.hostname or old[1] != binding.pool_uuid or old[2] != current[str(host.pk)][2]:
                raise OperationError(gettext_noop("Backup mapping changed. Check the backup target before using it."))
            uid = current[str(host.pk)][1]
            target_pool(conn, name, uid)
            if host in missing:
                binding.pool_uuid = uid
                binding.save(update_fields=["pool_uuid"])


def assign(cluster, hosts, connections, name, role, ctx):
    from django.db import transaction
    from computes.models import Compute
    from vmbackups.models import BackupPolicy, BackupTarget
    from vrtManager.backup import TARGET_TYPES, target_pool
    from .models import ClusterStorage

    if role not in ("media", "backup") or len(name) > 128:
        raise OperationError(gettext_noop("Invalid pool selection."))
    pools = [next((p for p in c.get_storages_info() if p["name"] == name), None) for c in connections]
    if not matching(pools) or pools[0]["type"] not in TARGET_TYPES:
        raise OperationError(gettext_noop("Select an active shared file pool."))
    record = PoolSharing.objects.filter(cluster=cluster, name=name).first()
    current = evidence(hosts, pools)
    if (record and record.mode == "local") or (pools[0]["type"] == "dir" and
            not (record and record.checked and record.evidence == current)):
        raise OperationError(gettext_noop("Verify shared storage first."))
    if record and (record.evidence.get("failed") or any(
            key in record.evidence and record.evidence[key] != value for key, value in current.items())):
        raise OperationError(gettext_noop("Verify shared storage first."))
    ids = [target_pool(c, name, p.get("pool_uuid")).UUIDString() for c, p in zip(connections, pools)]
    ctx.record_intent()
    check_access(cluster, hosts, connections, name)
    with transaction.atomic():
        settings, _ = ClusterStorage.objects.select_for_update().get_or_create(cluster=cluster)
        if role == "media":
            settings.media = name
            Compute.objects.filter(pk__in=[h.pk for h in hosts]).update(iso_pool=name)
        else:
            mapping = {h.pk: uid for h, uid in zip(hosts, ids)}
            target = BackupTarget.objects.filter(pools__compute__in=hosts, pools__pool=name).distinct().first()
            if target:
                if any(r.pool != name or mapping.get(r.compute_id) != r.pool_uuid for r in target.pools.all()):
                    raise OperationError(gettext_noop("Backup target membership or pool UUID has changed."))
            else:
                label = name if not BackupTarget.objects.filter(name=name).exists() else f"{name[:96]} ({cluster.pk})"
                target = BackupTarget.objects.create(name=label)
            for host in hosts:
                target.pools.get_or_create(compute=host, defaults={"pool": name, "pool_uuid": mapping[host.pk]})
            for policy in BackupPolicy.objects.select_for_update().exclude(target=target):
                members = set(policy.vms().values_list("compute_id", flat=True))
                if policy.compute_id in mapping or members.intersection(mapping):
                    if policy.tag_id or members.difference(mapping):
                        raise OperationError(gettext_noop("Split tag or cross-cluster schedules before changing the pool."))
                    policy.target = target
                    policy.save(update_fields=["target"])
            settings.backup = target
        settings.save()
        PoolSharing.objects.update_or_create(cluster=cluster, name=name,
                                             defaults={"checked": timezone.now(), "evidence": current})


def browse_pool(hosts, row, query):
    """Read one shared inventory and check references on every cluster member."""
    from django.core.paginator import Paginator
    from vmbackups.utils import backups_of
    from vrtManager.storage import wvmStorage
    from .jobs import is_iso

    name = row["name"]
    references, failures, backups = {}, [], {}
    volumes = None
    for host in hosts:
        try:
            conn = wvmStorage(host.hostname, host.login, host.password, host.type, name)
            if volumes is None:
                conn.refresh()
                volumes = conn.update_volumes()
            for path, users in conn.volume_users().items():
                references.setdefault(path, []).extend(f"{host.name} / {vm}" for vm in users)
        except libvirtError:
            failures.append(host.name)
    names = [v["name"] for v in volumes or []]
    # Check registered hosts outside the selected scope as well. A shared
    # filesystem may be mounted in more than one cluster.
    from computes.models import Compute
    from instances.utils import paths_used_on_other_computes
    candidates = {v["path"] for v in volumes or [] if v["path"] and v["path"] not in references}
    if candidates and not failures and Compute.objects.exclude(pk__in=[h.pk for h in hosts]).exists():
        try:
            for path in paths_used_on_other_computes(hosts[0], candidates, scanned=[h.pk for h in hosts]):
                references[path] = [_("Referenced on another host")]
        except libvirtError:
            failures.append(_("Other hosts"))
    for host in hosts:
        backups.update(backups_of(host, name, names))
    from instances.models import BinnedVM
    binned = {path: row.name for row in BinnedVM.objects.filter(ready=True).only("files", "name") for path in row.files}
    term = query.get("q", "").strip()[:200]
    category = query.get("show", "")
    labels = {"used": _("In use"), "review": _("Possible orphan"), "backup": _("Backup"), "bin": _("Wastebasket"),
              "iso": _("ISO"), "unknown": _("Unknown"), "other": _("Other")}
    items = []
    review_count = review_bytes = 0
    for vol in volumes or []:
        filename = vol["name"]
        users = references.get(vol["path"])
        if filename in backups:
            kind = "backup"
            users = [*(users or []), backups[filename].vm_name]
        elif vol["path"] in binned and users is None:
            kind, users = "bin", [binned[vol["path"]]]
        elif is_iso(filename):
            kind = "iso"
        elif users is not None:
            kind = "used"
        elif failures or not vol["path"]:
            kind = "unknown"
        elif (not row["is_backup"] and not row["is_media"] and row["pool"]["type"] in FILE_POOL_TYPES
              and filename.lower().endswith((".qcow2", ".raw", ".img"))):
            kind = "review"
            review_count += 1
            review_bytes += vol["allocation"]
        else:
            kind = "other"
        if category and category != kind:
            continue
        if term.casefold() in " ".join([filename, vol.get("type") or "", *(users or [])]).casefold():
            items.append(dict(vol, users=users, label=labels[kind], review=kind == "review"))
    ordering = query.get("order", "name")
    if ordering not in ("-allocation", "-size", "name"):
        ordering = "name"
    if ordering.startswith("-"):
        items.sort(key=lambda item: (-item[ordering[1:]], item["name"]))
    return dict(pool=row, failures=failures, categories=labels.items(), term=term, category=category,
                review_count=review_count, review_bytes=review_bytes, ordering=ordering, total_count=len(names),
                page=Paginator(items, 50).get_page(query.get("page")))
