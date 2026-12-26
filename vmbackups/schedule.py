"""Backup schedules, run by the worker about once a minute (its periodic
tasks): each schedule's VMs backed up once a local day within WINDOW of its
time, each VM's backups of the schedule beyond keep deleted, and each target
checked once a day. The jobs are the panel's own (operations.jobs.standing_in)."""

import datetime
import logging
from concurrent.futures import ThreadPoolExecutor

from django.db import close_old_connections, transaction
from django.core.exceptions import PermissionDenied
from django.utils import timezone
from django.utils.translation import gettext_noop as _
from libvirt import libvirtError

from computes.models import Compute
from computes.utils import refresh_instance_database
from operations import alerts, claims, jobs
from operations.models import Operation
from operations.utils import safe_text, said, say
from vrtManager.util import ConnectionFailed

from .jobs import beyond_keep
from .models import ATTEMPTS, Backup, BackupPolicy, BackupRun, BackupTarget

logger = logging.getLogger(__name__)

WINDOW = datetime.timedelta(hours=6)  # a run is admitted this long after its time, else skipped
NOT_STARTED = _("Not started within 6 hours of its time")
IN_MAINTENANCE = _("The host was in maintenance")
NO_OWNER = _("There is no active administrator for its jobs to run as")
RETRY_AFTER = datetime.timedelta(hours=1)  # a deletion or check that failed is tried again after this

# each compute's submissions in a task of their own, at most one a compute: with a thread for every
# compute, hung hosts take no thread a healthy host's task needs (threads start only when needed)
THREADS = 64
_pool = ThreadPoolExecutor(THREADS, thread_name_prefix="molnheim-schedule")
_tasks = {}  # compute id -> the future of its last task
_read = set()  # (compute id, local day) whose VMs an "every VM of" schedule has read from the host


def run_schedules(now=None):
    now = now or timezone.now()
    due = {}  # compute id -> [(policy, vm, day)]
    # computes whose VMs an "every VM of" schedule reads from the host first, once a day: a VM made
    # with virsh is in the database only once a page has read the host (its backup comes a pass later)
    read = {}
    for policy in BackupPolicy.objects.filter(enabled=True).select_related("owner", "compute"):
        for day, start in occurrences(policy, now):
            open_ = now < start + WINDOW
            if open_ and policy.compute_id and (policy.compute_id, day) not in _read and not policy.compute.maintenance:
                read[policy.compute_id] = day
            done = {run.instance_id for run in BackupRun.objects.filter(policy=policy, day=day).select_related("operation")
                    if not (open_ and _again(run, now))}
            for vm in policy.vms():
                if vm.pk in done:
                    continue
                in_maintenance = Compute.objects.filter(pk=vm.compute_id, maintenance_since__isnull=False).exists()
                if not open_:
                    _record(policy, vm, day, BackupRun.SKIPPED, say(IN_MAINTENANCE if in_maintenance else NOT_STARTED),
                            quiet=in_maintenance)  # the operator put the host in maintenance
                elif not in_maintenance:  # deferred while the window lasts
                    due.setdefault(vm.compute_id, []).append((policy.pk, vm.pk, day, start))
    for compute_id in due.keys() | read.keys():
        task = _tasks.get(compute_id)
        if task is None or task.done():
            _tasks[compute_id] = _pool.submit(_submit_all, compute_id, due.get(compute_id, []), read.get(compute_id))
    retain()
    check_targets(now)


def start_on(policy, day):
    """When the schedule starts on the day; None on one that is not its."""
    if str(day.weekday()) not in policy.weekdays:
        return None
    # in UTC: the window is real hours, also on a day the clocks change
    return datetime.datetime.combine(day, policy.time, tzinfo=timezone.get_default_timezone()).astimezone(datetime.timezone.utc)


def upcoming(policy, now):
    """Its next start, or None when it has no days."""
    today = timezone.localtime(now, timezone.get_default_timezone()).date()
    return next((start for ahead in range(9) if (start := start_on(policy, today + datetime.timedelta(days=ahead))) and start > now), None)


def last_closed(policy, now):
    """Its last start whose window has closed, since the schedule was made."""
    today = timezone.localtime(now, timezone.get_default_timezone()).date()
    return next((start for ago in range(9) if (start := start_on(policy, today - datetime.timedelta(days=ago))) and policy.created_at <= start and start + WINDOW <= now), None)


def occurrences(policy, now):
    """(local day, instant) of the schedule's times yesterday and today, of its days, that
    have come and are not older than the schedule: a late time's window goes
    on after midnight. A time a spring-forward gap skips falls an hour later
    (zoneinfo, fold 0); a time repeated in autumn is its first."""
    zone = timezone.get_default_timezone()
    today = timezone.localtime(now, zone).date()
    for day in (today - datetime.timedelta(days=1), today):
        if (start := start_on(policy, day)) and policy.created_at <= start <= now:
            yield day, start


def _record(policy, vm, day, state, note=(), operation=None, quiet=False):
    """The run of the day; one not submitted is an alert unless quiet."""
    with transaction.atomic():  # the run and its alert together: a worker stopped between them loses neither
        _run, made = BackupRun.objects.get_or_create(policy=policy, instance=vm, day=day,
                                                     defaults={"state": state, "note": list(note), "operation": operation})
        if made and state != BackupRun.SUBMITTED and not quiet:
            alerts.alert(say(_("Scheduled backup not taken: %(vm)s"), vm=vm.name),
                         say(_("The schedule %(schedule)s did not back up %(vm)s on %(day)s: %(reason)s"),
                             schedule=policy.name, vm=vm.name, day=day.isoformat(), reason=list(note)),
                         event="backup.failed", vm=vm, path="/backups/")


def _again(run, now):
    """Whether the run's job failed long enough ago, and its window goes on."""
    return run.next_try is not None and run.next_try <= now


def _submit_all(compute_id, items, read_day=None):
    """One compute's due backups, one after another, each checked again as
    it comes: the task may have waited for a thread. A busy target or an
    unreachable host is tried again at the next pass. With read_day, the host's
    VMs are read into the database first; a read that did not sync them is
    tried again at the next pass."""
    try:
        compute = Compute.objects.filter(pk=compute_id, maintenance_since__isnull=True).first() if read_day else None
        try:
            if compute is not None and refresh_instance_database(compute):
                _read.add((compute_id, read_day))
        except Exception:  # the backups of the VMs known still go
            logger.exception("Reading the VMs of compute %s for its backup schedule failed", compute_id)
        for policy_id, vm_id, day, start in items:
            _submit(policy_id, vm_id, day, start)
    finally:
        close_old_connections()  # a thread of the pool: its connection is its own


def _submit(policy_id, vm_id, day, start):
    policy = BackupPolicy.objects.select_related("owner").filter(pk=policy_id, enabled=True).first()
    now = timezone.now()
    if policy is None or now >= start + WINDOW or (day, start) not in set(occurrences(policy, now)):
        return  # disabled, deleted or its time moved meanwhile, or its window ended: the next pass decides
    vm = policy.vms().filter(pk=vm_id).first()
    if vm is None:
        return
    run = BackupRun.objects.filter(policy=policy, instance=vm, day=day).select_related("operation").first()
    if run is not None and not _again(run, now):
        return
    if Compute.objects.filter(pk=vm.compute_id, maintenance_since__isnull=False).exists():
        return
    user = jobs.standing_in(policy.owner)
    if user is None:
        _refused(run, policy, vm, day, say(NO_OWNER))
        return
    # the same key for the same run: a worker stopped before the row was written gets the same job back
    key = f"bk-{policy.pk}-{vm.pk}-{day:%Y%m%d}" + (f"-{run.attempts}" if run else "")
    raw = {"instance": vm.pk, "target": policy.target_id, "frozen": policy.frozen, "policy": policy.pk,
           "deadline": (start + WINDOW).isoformat()}  # a job that waited past it for a worker slot does not start
    try:
        op = jobs.submit("backup.create", user, raw, key, by=jobs.PANEL)
    except (claims.Busy, ConnectionFailed):
        return
    except (libvirtError, PermissionDenied, jobs.SubmissionConflict) as err:  # it would be refused again
        _refused(run, policy, vm, day, said(err) if str(err) else say(type(err).__name__))
        return
    except Exception as err:
        logger.error("schedule %s: backup of %s not submitted: %s", policy.name, vm.name, safe_text(err))
        return
    if run is None:
        _record(policy, vm, day, BackupRun.SUBMITTED, operation=op)
        return
    with transaction.atomic():
        # the failed job is no longer something to look at: the new one tells how the backup went
        Operation.objects.filter(pk=run.operation_id, resolution="").update(resolution=Operation.RETRIED, resolved_at=now)
        BackupRun.objects.filter(pk=run.pk, attempts=run.attempts).update(operation=op, attempts=run.attempts + 1)


def _refused(run, policy, vm, day, reason):
    """A backup that would be refused again: the run of the day failed; one that was tried before keeps its job's error."""
    if run is None:
        _record(policy, vm, day, BackupRun.FAILED, reason)
    else:
        BackupRun.objects.filter(pk=run.pk).update(attempts=ATTEMPTS)


def _attempt_key(base):
    """The submission key of the next attempt of a job named base: the
    running or ended one's own, so it is not submitted twice; a new one an
    hour after a failed or cancelled one; None before that."""
    attempts = Operation.objects.filter(submission_key__startswith=f"{base}-")
    last = attempts.order_by("-created_at").first()
    if last is None:
        return f"{base}-0"
    if last.state not in (Operation.FAILED, Operation.CANCELLED):
        return last.submission_key
    if last.finished_at and timezone.now() - last.finished_at < RETRY_AFTER:
        return None
    return f"{base}-{attempts.count()}"


def retain():
    """Each schedule's backups of a VM beyond keep that no backup builds on,
    oldest first: one
    deletion a target at a time (its claim admits one), the rest at the next
    passes. Backups by hand and those of removed VMs are left alone."""
    tried = set()
    for policy in BackupPolicy.objects.select_related("owner"):
        if policy.target_id in tried or (user := jobs.standing_in(policy.owner)) is None:
            continue
        vms = (Backup.objects.filter(policy=policy, state=Backup.READY, instance__isnull=False)
               .order_by().values_list("instance_id", flat=True).distinct())  # no created_at in the distinct
        for instance_id in vms:
            # a chain goes when all of it is beyond keep, newest first: only a backup nothing builds on is deleted
            beyond = [b for b in beyond_keep(policy, instance_id) if not b.depended_on() and not b.copies.filter(state=Backup.CREATING).exists()]
            if beyond:
                tried.add(policy.target_id)
                if (key := _attempt_key(f"rt-{beyond[-1].uuid.hex}")) is None:
                    break
                try:
                    jobs.submit("backup.delete", user, {"backup": str(beyond[-1].uuid), "retention": policy.pk},
                                key, by=jobs.PANEL)
                except Exception as err:  # busy, or refused: the next pass looks again
                    logger.info("schedule %s: retention waits: %s", policy.name, safe_text(err))
                break


def check_targets(now):
    """A backup.check job for each target not checked today, as the first
    active superuser; a busy target is checked at a later pass."""
    today = timezone.localtime(now).date()
    user = jobs.standing_in(None)
    if user is None:
        return
    for target in BackupTarget.objects.filter(pools__isnull=False).distinct():
        if target.checked_at and timezone.localtime(target.checked_at).date() >= today:
            continue
        if (key := _attempt_key(f"ck-{target.pk}-{today:%Y%m%d}")) is None:
            continue
        try:
            jobs.submit("backup.check", user, {"target": target.pk}, key, by=jobs.PANEL)
        except Exception as err:
            logger.info("target %s: check waits: %s", target.name, safe_text(err))
