from django.db.models import Q, prefetch_related_objects
from django.utils.translation import gettext, gettext_noop
from libvirt import libvirtError
from lxml import etree

from operations import claims
from operations.models import Claim
from storages.forms import inside
from vrtManager.backup import wvmBackup
from vrtManager.util import InUse

from .models import Backup, BackupPolicy, BackupTarget, BackupTargetPool, last_backups


def inside_vm_pool(conn, pool):
    """The name of another pool of the host whose directory holds the target
    pool's: its backups would share that storage's failures."""
    path = etree.fromstring(pool.XMLDesc(0)).findtext("target/path").rstrip("/")
    for name, (_pool, directory) in conn.file_pools().items():
        if name != pool.name() and inside(path, directory):
            return name
    return None


def backups_of(compute, pool, volumes):
    """{volume name: its backup} for those of volumes that are files of a backup in the compute's pool."""
    if not volumes:
        return {}
    backups = list(Backup.objects.filter(target__pools__compute=compute, target__pools__pool=pool)
                   .only("prefix", "vm_name"))
    return {volume: backup for volume in volumes for backup in backups if backup.owns(volume)}


def refuse_backup_volume(compute, pool, volume):
    """A volume of a backup is deleted with its backup, on the Backups pages."""
    if backup := backups_of(compute, pool, [volume]).get(volume):
        raise InUse(
            gettext_noop("Volume %(volume)s belongs to a backup of %(vm)s; delete the backup on the Backups page"),
            volume=volume,
            vm=backup.vm_name,
        )


def refuse_target_pool(compute, pool):
    row = BackupTargetPool.objects.filter(compute=compute, pool=pool).select_related("target").first()
    if row:
        raise InUse(
            gettext_noop("Storage pool %(pool)s is backup target %(target)s; remove it from the target first"),
            pool=pool,
            target=row.target.name,
        )


def pool_stop_claims(compute, pool):
    """The claims that keep out a pool's jobs while it is stopped or deleted: the pool's, and its
    backup targets' if it is one or more (backup jobs claim the target)."""
    keys = {claims.pool_key(compute.pk, pool): Claim.EXCLUSIVE}
    for target in BackupTargetPool.objects.filter(compute=compute, pool=pool).values_list("target_id", flat=True):
        keys[claims.backup_target_key(target)] = Claim.EXCLUSIVE
    return keys


def pending_deletes():
    """The UUIDs of the backups a deletion job was asked for and has not
    finished: shown as being deleted before the job marks them."""
    from operations.models import Operation

    ops = Operation.objects.filter(kind="backup.delete", state__in=Operation.ACTIVE).values_list("params", flat=True)
    return {params["backup"] for params in ops}


def host_targets(compute):
    """The backup targets with a storage pool on the host; the one its cluster names, when it names one."""
    from storages.models import storage_for

    targets = BackupTarget.objects.filter(pools__compute=compute)
    settings = storage_for(compute)
    return targets.filter(pk=settings.backup_id) if settings and settings.backup_id else targets


def targets_by_host(hosts):
    """{pk of the host: host_targets} of many, asked for together."""
    from storages.models import ClusterStorage

    hosts = list(hosts)
    prefetch_related_objects(hosts, "tags")  # a host's site is one of them
    named = {(one.cluster.customer, one.cluster.datacenter, one.cluster.name): one.backup_id
             for one in ClusterStorage.objects.exclude(backup=None).select_related("cluster")}
    found = {host.pk: {} for host in hosts}
    only = {host.pk: named.get((host.customer, host.site_name, host.cluster)) if host.cluster else None for host in hosts}
    for pool in BackupTargetPool.objects.filter(compute__in=found).select_related("target").order_by("target__name", "target_id"):
        if only[pool.compute_id] in (None, pool.target_id):
            found[pool.compute_id][pool.target_id] = pool.target
    return {pk: list(targets.values()) for pk, targets in found.items()}


def vm_tab(instance, user):
    """The VM page's Backups tab: the VM's backups, the targets of its host,
    and why it cannot be backed up, if it cannot. A VM owner sees only
    targets open to VM owners, and no schedule."""
    owner = not user.is_superuser
    targets = host_targets(instance.compute)
    rows = instance.backups.select_related("target", "operation")
    if owner:
        targets, rows = targets.filter(owners=True), rows.filter(target__owners=True)
    targets = list(targets.order_by("name"))
    problem = None
    if not targets:
        problem = (gettext("You cannot back up this VM yourself. Ask an administrator to open a backup target for it.") if owner
                   else gettext("No backup target has a storage pool on this VM's host."))
    schedules = [] if owner else BackupPolicy.objects.filter(
        Q(instances=instance) | Q(compute=instance.compute_id) | Q(tag__instances=instance)).distinct().order_by("name")
    return {"rows": rows, "targets": targets, "problem": problem, "schedules": schedules,
            "pending_deletes": pending_deletes(), "by_others": last_backups([instance.uuid]).get(instance.uuid) if owner and not rows else None}


def backup_problem(instance):
    """Check libvirt only when the user opens the tab. Jobs recheck before writing."""
    # Avoid probing libvirt again while the worker is already copying this VM.
    if Claim.objects.filter(resource=claims.instance_key(instance.uuid), operation__kind="backup.create").exists():
        return gettext("A backup job already holds this VM. Check Jobs for its status.")
    c = instance.compute
    try:
        wvmBackup(c.hostname, c.login, c.type, instance.name, uuid=instance.uuid).backup_plan()
    except libvirtError as err:
        return str(err)
    return ""
