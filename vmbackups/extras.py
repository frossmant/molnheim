"""What a backup schedule does with its backups, run by the worker about once a minute: copies of each VM's
newest one in a second target, kept by numbers of their own, and restore tests."""
import datetime
import logging
from concurrent.futures import ThreadPoolExecutor

from django.db import close_old_connections
from django.db.models import Max
from django.utils import timezone
from django.utils.translation import gettext_noop as _
from libvirt import libvirtError

from computes.models import Compute
from operations import claims, jobs
from operations.models import Operation
from operations.utils import safe_text, said, say
from vrtManager.util import ConnectionFailed

from .jobs import _connect, _vm_pool, beyond_keep
from .models import Backup, BackupPolicy, RestoreTest
from .schedule import _active_superuser, _attempt_key

logger = logging.getLogger(__name__)

NO_ROOM = _("No host of the backup target has the memory free, and a storage pool of the VM's name, for a copy of it")
RESERVE = 10  # % of a host's memory a test leaves free
_pool = ThreadPoolExecutor(1, thread_name_prefix="molnheim-restore-test")
_task = None  # one test at a time, chosen apart: it asks the hosts


def run(now=None):
    global _task
    now = now or timezone.now()
    copy()
    settle()
    if (_task is None or _task.done()) and (due := next(iter(due_tests(now)), None)):
        _task = _pool.submit(_test, due.pk)


def newest(policy):
    """{VM's id: its newest backup of the schedule that can be restored}."""
    found = {}
    for backup in (Backup.objects.filter(policy=policy, target=policy.target_id, state=Backup.READY, instance__isnull=False)
                   .select_related("parent", "instance__compute").order_by("created_at")):
        if not backup.damaged_in_chain():
            found[backup.instance_id] = backup
    return found


def copy():
    """A job for each newest backup not in the second target yet, and one deletion there of those beyond keep;
    a job holds its target, so the others come at the next passes."""
    for policy in BackupPolicy.objects.filter(copy_target__isnull=False, enabled=True).select_related("owner"):
        if not _active_superuser(policy.owner):
            continue
        done = set(Backup.objects.filter(copy_policy=policy, target=policy.copy_target_id, state__in=Backup.LIVING)
                   .values_list("copy_of", flat=True))
        for backup in newest(policy).values():
            if backup.pk not in done and (key := _attempt_key(f"cp-{backup.uuid.hex}")):
                _submit("backup.copy", policy, {"backup": str(backup.uuid), "target": policy.copy_target_id, "policy": policy.pk}, key)
    for policy in BackupPolicy.objects.filter(copies__isnull=False).select_related("owner").distinct():
        if not _active_superuser(policy.owner):
            continue
        for vm in Backup.objects.filter(copy_policy=policy, instance__isnull=False).order_by().values_list("instance", flat=True).distinct():
            if beyond := beyond_keep(policy, vm, copies=True):
                if key := _attempt_key(f"rt-{beyond[-1].uuid.hex}"):
                    _submit("backup.delete", policy, {"backup": str(beyond[-1].uuid), "retention": policy.pk}, key)
                break


def _submit(kind, policy, raw, key):
    try:
        jobs.submit(kind, policy.owner, raw, key)
    except Exception as err:  # busy, or refused: the next pass looks again
        logger.info("schedule %s: %s waits: %s", policy.name, kind, safe_text(err))


def settle():
    for row in RestoreTest.objects.filter(state=RestoreTest.SUBMITTED).select_related("operation"):
        job = row.operation
        if job is not None and job.state not in (Operation.SUCCEEDED, Operation.FAILED, Operation.CANCELLED):
            continue
        if job is None or job.state == Operation.CANCELLED:
            row.state, row.note = RestoreTest.SKIPPED, say(_("The job was cancelled"))
        elif job.state == Operation.SUCCEEDED:
            row.state, row.note = RestoreTest.PASSED, job.result.get("note", [])
        else:
            row.state, row.note = RestoreTest.FAILED, job.error
        row.save(update_fields=["state", "note"])


def due_tests(now):
    """The schedules with a test to run now: at most one a day each, an hour after its backups begin, as many a
    week as it says."""
    if RestoreTest.objects.filter(state=RestoreTest.SUBMITTED).exists():
        return
    local = timezone.localtime(now)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    monday = midnight - datetime.timedelta(days=local.weekday())
    for policy in BackupPolicy.objects.filter(test_weekly__gt=0, enabled=True).select_related("owner").order_by("name"):
        start = local.replace(hour=policy.time.hour, minute=policy.time.minute, second=0, microsecond=0) + datetime.timedelta(hours=1)
        if start.date() != local.date():  # a schedule just before midnight: early in the day
            start = midnight
        if (_active_superuser(policy.owner) and now >= start and not policy.tests.filter(at__gte=midnight).exists()
                and policy.tests.filter(at__gte=monday).count() < policy.test_weekly):
            yield policy


def _test(policy_id):
    try:
        start_test(BackupPolicy.objects.select_related("owner", "target").get(pk=policy_id))
    except (claims.Busy, ConnectionFailed, BackupPolicy.DoesNotExist):
        pass  # at a later pass
    except Exception as err:
        logger.error("restore test: %s", safe_text(err))
    finally:
        close_old_connections()  # the pool's thread: its connection is its own


def start_test(policy, user=None):
    """Tests the VM of the schedule whose test is the longest ago; its row, or None without a backup."""
    last = dict(policy.tests.exclude(state=RestoreTest.SKIPPED).order_by().values_list("instance").annotate(Max("at")))
    vms = set(policy.vms().values_list("pk", flat=True))
    backups = [b for b in newest(policy).values() if b.instance_id in vms]
    if not backups:
        return None
    never = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    skipped = dict(policy.tests.filter(state=RestoreTest.SKIPPED).order_by().values_list("instance").annotate(Max("at")))
    backup = min(backups, key=lambda b: (last.get(b.instance_id, never), skipped.get(b.instance_id, never), b.instance.name))
    row = RestoreTest(policy=policy, instance=backup.instance, backup=backup, taken_at=backup.created_at)
    place = _place(backup)
    if place is None:
        row.state, row.note = RestoreTest.SKIPPED, say(NO_ROOM)
        row.save()
        return row
    compute, pool = place
    raw = {"backup": str(backup.uuid), "compute": compute.pk, "pool": pool, "agent": backup.instance.agent_issue == "" and _has_agent(backup),
           "name": f"restore-test-{backup.uuid.hex[:8]}"}
    try:
        row.operation = jobs.submit("backup.test", user or policy.owner, raw, f"test-{backup.uuid.hex[:12]}-{timezone.now():%Y%m%d%H%M}")
        row.state = RestoreTest.SUBMITTED
    except (claims.Busy, ConnectionFailed):
        raise
    except libvirtError as err:  # refused as it would be again: the next VM's turn comes
        row.state, row.note = RestoreTest.SKIPPED, said(err)
    row.save()
    return row


def _has_agent(backup):
    """Whether its VM's agent is connected now: then the copy's is waited for."""
    try:
        return backup.instance.proxy.is_agent_ready()
    except libvirtError:
        return False


def _place(backup):
    """(host, storage pool) for the copy: the VM's host, else another of the target, with the memory free."""
    vm = backup.instance
    pool, memory = _vm_pool(vm), vm.proxy.get_memory(config=True) * 2**20
    hosts = Compute.objects.filter(backuptargetpool__target=backup.target_id, maintenance_since__isnull=True).order_by("name")
    for host in sorted(hosts, key=lambda host: host.pk != vm.compute_id):
        if host.read_only or not (given := host.capacity):
            continue
        if given["memory"] - given["assigned"]["running"] - memory < given["memory"] * RESERVE // 100:
            continue
        try:
            if pool in _connect(host).file_pools():
                return host, pool
        except libvirtError:
            continue
    return None
