"""VM activity comes from the same exclusive claims that serialize mutations."""
from django.utils.translation import gettext as _

from operations.claims import Busy, instance_key
from operations.models import Claim, Operation


def reservations():
    return Claim.objects.filter(mode=Claim.EXCLUSIVE, operation__state__in=Operation.ACTIVE,
                                resource__startswith=instance_key(""))


def busy_vms():
    """The UUIDs of the VMs whose QEMU is not asked for anything while a job works on them (vrtManager.domstats)."""
    prefix = instance_key("")
    return frozenset(resource.removeprefix(prefix) for resource in
                     reservations().exclude(operation__kind="instance.restart").values_list("resource", flat=True))


def current_job(vm):
    claim = reservations().filter(resource=instance_key(vm.uuid)).select_related("operation").first()
    return claim.operation if claim else None


def blocks_reads(vm):
    # Restart waits for guest shutdown between short domain calls.
    job = current_job(vm)
    return job is not None and job.kind != "instance.restart"


def require_idle(vm):
    """Avoid blocking live preflight reads. Admission still locks atomically."""
    if blocker := current_job(vm):
        raise Busy(instance_key(vm.uuid), blocker)
    return vm


def activity(kind):
    if kind == "instance.restart":
        return {"icon": "arrow-clockwise", "label": _("Restart with saved settings")}
    if kind == "instance.shutdown":
        return {"icon": "power", "label": _("Shutting down")}
    if kind == "backup.create":
        return {"icon": "archive-fill", "label": _("Backup in progress")}
    if kind in ("instance.migrate", "instance.auto_balance"):
        return {"icon": "arrow-left-right", "label": _("Migration in progress")}
    if kind.startswith("snapshot."):
        return {"icon": "camera-fill", "label": _("Snapshot operation in progress")}
    if kind == "patches.install":
        return {"icon": "shield-check", "label": _("Installing patches")}
    if kind.startswith("backup.restore"):
        return {"icon": "arrow-counterclockwise", "label": _("Restore in progress")}
    if kind == "disk.move":
        return {"icon": "device-hdd", "label": _("Disk move in progress")}
    if kind == "instance.clone":
        return {"icon": "files", "label": _("Cloning in progress")}
    return {"icon": "hourglass-split", "label": _("VM job in progress")}


def percent_done(done, total):
    return max(0, min(100, done * 100 // total)) if total and total > 0 and done is not None else None


def inventory_activity():
    result = {}
    for key, kind, done, total in reservations().values_list(
            "resource", "operation__kind", "operation__progress_done", "operation__progress_total"):
        item = activity(kind)
        percent = percent_done(done, total)
        if percent is not None:
            item["percent"] = percent
        result[key.removeprefix(instance_key(""))] = item
    return result
