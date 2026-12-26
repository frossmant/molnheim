import datetime
import re
import uuid

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop

from computes.models import Compute, Tag
from instances import chosen
from instances.models import Instance
from operations.models import Operation
from vrtManager.backup import backup_prefix


JOB_CANCELLED = gettext_noop("The job was cancelled")


def test_copies():
    """The UUIDs of the VMs a restore test made and removes again."""
    return [intent["uuid"] for intent in Operation.objects.filter(
        kind="backup.test", state__in=[*Operation.ACTIVE, Operation.UNCERTAIN], resolution="").values_list("intent", flat=True)
        if intent.get("uuid")]


ATTEMPTS = 3  # of a schedule's backup of a VM on a day, while its window lasts
TRY_AGAIN_AFTER = datetime.timedelta(minutes=15)
MAX_BACKUPS = 16  # at once into one target: what the worker runs at most


class BackupTarget(models.Model):
    """Storage the backups go to: a pool on each compute that sees it."""

    name = models.CharField(max_length=128, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    checked_at = models.DateTimeField(null=True)  # its last target check that ended
    owners = models.BooleanField(default=False)  # VM owners with the backup permission may use it
    # backups that may run into it at once; the others wait
    max_backups = models.PositiveSmallIntegerField(default=1, validators=[MinValueValidator(1), MaxValueValidator(MAX_BACKUPS)])
    # MiB a second the live backups into it copy at most, together (jobs.Pace); 0: as fast as they can
    max_speed = models.PositiveIntegerField(default=0, validators=[MaxValueValidator(100_000)])

    def __str__(self):
        return self.name

    def pool_on(self, compute):
        return self.pools.filter(compute=compute).first()


class BackupTargetPool(models.Model):
    """The target's pool on one compute; its UUID is checked before each use,
    so a pool replaced by another of the same name is refused. A removed
    compute takes its pool row with it: the backups stay in the target."""

    target = models.ForeignKey(BackupTarget, on_delete=models.CASCADE, related_name="pools")
    compute = models.ForeignKey(Compute, on_delete=models.CASCADE)
    pool = models.CharField(max_length=128)
    pool_uuid = models.CharField(max_length=36)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["target", "compute"], name="one_pool_per_target_and_compute")]


def both_targets(first, second):
    """The hosts, not in maintenance first, that have a pool of both targets."""
    return list(Compute.objects.filter(backuptargetpool__target=first).filter(backuptargetpool__target=second)
                .order_by(models.F("maintenance_since").asc(nulls_first=True), "name"))


class BackupPolicy(models.Model):
    """A schedule: its VMs (those chosen, every VM of a compute, or every VM with a tag) backed
    up into its target on its days at its time, the newest keep of each VM
    kept. Its jobs are the panel's own; owner is who saved it last."""

    name = models.CharField(max_length=64, unique=True)
    target = models.ForeignKey(BackupTarget, on_delete=models.PROTECT, related_name="policies")
    compute = models.ForeignKey(Compute, on_delete=models.CASCADE, null=True, blank=True)
    instances = models.ManyToManyField(Instance, blank=True, related_name="backup_policies")
    # a tag a schedule backs up is not deleted: the schedule would back up nothing
    tag = models.ForeignKey(Tag, on_delete=models.PROTECT, null=True, blank=True, related_name="backup_policies")
    vm_groups = models.JSONField(default=list, blank=True)  # [[cluster's key, path]]: VM groups of the inventory, with those inside them
    time = models.TimeField()  # in the panel's time zone
    weekdays = models.CharField(max_length=7, default="0123456")  # Monday is 0
    keep = models.PositiveSmallIntegerField()
    # also kept: the newest backup of each of the newest N weeks and months that have one (0: none)
    keep_weekly = models.PositiveSmallIntegerField(default=0)
    keep_monthly = models.PositiveSmallIntegerField(default=0)
    full_every = models.PositiveSmallIntegerField(default=1)  # a full backup every N; the others incremental
    frozen = models.BooleanField(default=False)
    enabled = models.BooleanField(default=True)
    # its VMs whose newest backup is restored and started in a week, as a test (jobs.TestBackup); 0: none
    test_weekly = models.PositiveSmallIntegerField(default=0)
    # each VM's newest backup copied, as a full one, to a second target that keeps them by its own numbers
    copy_target = models.ForeignKey(BackupTarget, on_delete=models.PROTECT, null=True, blank=True, related_name="copy_policies")
    copy_keep = models.PositiveSmallIntegerField(default=7)
    copy_keep_weekly = models.PositiveSmallIntegerField(default=0)
    copy_keep_monthly = models.PositiveSmallIntegerField(default=0)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(keep__gte=1), name="policy_keeps_one")]

    def __str__(self):
        return self.name

    def vms(self):
        """Its VMs now: a compute's or a tag's are those it has at this moment, templates and the copies of a
        restore test left out."""
        if chosen.scope_of(self) != "instances":
            found = chosen.vms_of(self).order_by("name")
            return found if self.tag_id else found.exclude(uuid__in=test_copies())
        return self.instances.select_related("compute").order_by("name")


def next_try(job, attempts):
    """When a schedule's failed backup is tried again: not after its window, nor one somebody cancelled."""
    if job.state != Operation.FAILED or not job.finished_at or attempts >= ATTEMPTS or not job.params.get("deadline"):
        return None
    at = job.finished_at + TRY_AGAIN_AFTER
    return at if at < parse_datetime(job.params["deadline"]) else None


class BackupRun(models.Model):
    """A schedule's backup of one VM on one day: what it submitted, or why not."""

    SUBMITTED, SKIPPED, FAILED, SUCCEEDED = "submitted", "skipped", "failed", "succeeded"
    # succeeded and failed also once its job has ended and the job history drops the job (keep_job_end)
    STATES = [(SUBMITTED, "submitted"), (SKIPPED, "skipped"), (FAILED, "failed"), (SUCCEEDED, "succeeded")]
    RUNNING = "running"  # what came of it, its job's end included (outcome)
    OUTCOMES = {SUCCEEDED: _("Backed up"), RUNNING: _("Running"), FAILED: _("Failed"), SKIPPED: _("Skipped")}

    policy = models.ForeignKey(BackupPolicy, on_delete=models.CASCADE, related_name="runs")
    instance = models.ForeignKey(Instance, on_delete=models.CASCADE, related_name="backup_runs")
    day = models.DateField()  # the local day of the schedule's time
    state = models.CharField(max_length=16, choices=STATES)
    operation = models.ForeignKey(Operation, on_delete=models.SET_NULL, null=True)
    note = models.JSONField(default=list)  # messages (operations.utils.say), shown in the reader's language
    created_at = models.DateTimeField(auto_now_add=True)
    attempts = models.PositiveSmallIntegerField(default=1)  # operation is the last one's

    class Meta:
        constraints = [models.UniqueConstraint(fields=["policy", "instance", "day"], name="one_run_per_day")]

    @property
    def next_try(self):
        """When its failed job is tried again; None when it is not."""
        return next_try(self.operation, self.attempts) if self.state == self.SUBMITTED and self.operation_id else None

    @classmethod
    def outcome_of(cls, state, job_state):
        """Its state; a submitted run's as its job goes."""
        if state != cls.SUBMITTED:
            return state
        if job_state == Operation.SUCCEEDED:
            return cls.SUCCEEDED
        return cls.RUNNING if job_state in Operation.ACTIVE else cls.FAILED

    @property
    def outcome(self):
        return self.outcome_of(self.state, self.operation.state if self.operation_id else None)

    @property
    def outcome_label(self):
        return self.OUTCOMES[self.outcome]

    @property
    def reason(self):
        """Why it did not back up: its note, else its job's error."""
        if self.note or not self.operation_id:
            return self.note
        if self.operation.state == Operation.CANCELLED and not self.operation.error:
            from operations.utils import say  # operations.utils imports the models

            return say(JOB_CANCELLED)
        return self.operation.error

    @classmethod
    def keep_job_end(cls, job):
        """Its runs keep what the job came to, which is gone with the job."""
        for run in cls.objects.filter(operation=job, state=cls.SUBMITTED).select_related("operation"):
            run.state = cls.SUCCEEDED if job.state == Operation.SUCCEEDED else cls.FAILED
            run.note = run.reason
            run.save(update_fields=["state", "note"])


UUID_IN_NAME = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class Backup(models.Model):
    CREATING, READY, FAILED, DELETING, MISSING = "creating", "ready", "failed", "deleting", "missing"
    STATES = [(CREATING, "creating"), (READY, "ready"), (FAILED, "failed"), (DELETING, "deleting"), (MISSING, "missing")]
    LIVING = (CREATING, READY, MISSING, DELETING)  # its files are or will be in the target
    OFFLINE, FROZEN, CRASH = "offline", "frozen", "crash"
    CONSISTENCIES = [(OFFLINE, "offline"), (FROZEN, "frozen"), (CRASH, "crash-consistent")]

    uuid = models.UUIDField(unique=True, default=uuid.uuid4, editable=False)
    target = models.ForeignKey(BackupTarget, on_delete=models.PROTECT, related_name="backups")
    instance = models.ForeignKey(Instance, on_delete=models.SET_NULL, null=True, related_name="backups")
    # kept when the VM row is gone
    vm_uuid = models.CharField(max_length=36)
    vm_name = models.CharField(max_length=255)
    compute_name = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True)
    state = models.CharField(max_length=16, choices=STATES, default=CREATING)
    consistency = models.CharField(max_length=16, choices=CONSISTENCIES, blank=True)
    size = models.BigIntegerField(default=0)  # bytes in the target
    manifest = models.JSONField(default=dict)
    operation = models.ForeignKey(Operation, on_delete=models.SET_NULL, null=True)
    policy = models.ForeignKey(BackupPolicy, on_delete=models.SET_NULL, null=True, related_name="backups")
    # an incremental backup's base; its disk files have the parent's as backing files
    parent = models.ForeignKey("self", on_delete=models.SET_NULL, null=True, related_name="children")
    copy_of = models.ForeignKey("self", on_delete=models.SET_NULL, null=True, related_name="copies")
    copy_policy = models.ForeignKey(BackupPolicy, on_delete=models.SET_NULL, null=True, related_name="copies")  # that keeps it
    checkpoint = models.CharField(max_length=64, blank=True)  # the VM's checkpoint made with it
    # whose job made it: a VM owner's own backups count in their backup quota
    taken_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    prefix = models.CharField(max_length=128)  # every file of the backup in the target begins with it and "-"
    # its last verification (backup.verify) that read the files: when, and what it found wrong with them or
    # with those of the backups it builds on (messages, operations.utils.say); empty: nothing
    verified_at = models.DateTimeField(null=True)
    damage = models.JSONField(default=list)

    class Meta:
        ordering = ["-created_at"]

    @property
    def being_made(self):
        """Its job still runs. One that ended uncertain (its host unreachable) leaves the row creating: it is
        deleted like a failed one."""
        return self.state == self.CREATING and self.operation_id is not None and self.operation.state in Operation.ACTIVE

    def damaged_in_chain(self):
        """It, or the first backup it builds on, that a verification found damaged; None."""
        backup, seen = self, set()
        while backup is not None and not backup.damage and backup.pk not in seen:  # a broken chain may loop
            seen.add(backup.pk)
            backup = backup.parent
        return backup if backup is not None and backup.damage else None

    def depended_on(self):
        """Whether a backup builds on this one: a failed one holds nothing."""
        return self.children.filter(state__in=self.LIVING).exists()

    def owns(self, name):
        """Whether the target's file name is one of this backup's: its prefix, then no other backup's UUID (a
        VM may be named "<this prefix>-x", and its backups' files begin with this prefix too)."""
        return name.startswith(self.prefix + "-") and not UUID_IN_NAME.search(name, len(self.prefix))

    def save(self, *args, **kwargs):
        if not self.prefix:
            self.prefix = backup_prefix(self.vm_name, self.uuid)
        super().save(*args, **kwargs)


class BackupFile(models.Model):
    DISK, NVRAM, TPM, DOMAIN, MANIFEST = "disk", "nvram", "tpm", "domain", "manifest"
    ROLES = [(DISK, "disk"), (NVRAM, "nvram"), (TPM, "tpm"), (DOMAIN, "domain"), (MANIFEST, "manifest")]

    backup = models.ForeignKey(Backup, on_delete=models.CASCADE, related_name="files")
    role = models.CharField(max_length=16, choices=ROLES)
    dev = models.CharField(max_length=32, blank=True)  # a disk's target, a TPM state file's name
    volume = models.CharField(max_length=255)
    format = models.CharField(max_length=16, blank=True)
    capacity = models.BigIntegerField(default=0)
    size = models.BigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True)


class RestoreTest(models.Model):
    """A schedule's backup restored as a VM without a network and started, to see that it does."""

    SUBMITTED, PASSED, FAILED, SKIPPED = "submitted", "passed", "failed", "skipped"
    LABELS = {SUBMITTED: _("Running"), PASSED: _("Passed"), FAILED: _("Failed"), SKIPPED: _("Skipped")}

    policy = models.ForeignKey(BackupPolicy, on_delete=models.CASCADE, related_name="tests")
    instance = models.ForeignKey(Instance, on_delete=models.CASCADE, related_name="restore_tests")
    backup = models.ForeignKey(Backup, on_delete=models.SET_NULL, null=True, related_name="tests")
    taken_at = models.DateTimeField()  # when the backup was, which may be deleted
    operation = models.ForeignKey(Operation, on_delete=models.SET_NULL, null=True)
    at = models.DateTimeField(auto_now_add=True)
    state = models.CharField(max_length=12)
    note = models.JSONField(default=list)

    class Meta:
        ordering = ["-at", "-pk"]

    @property
    def label(self):
        return self.LABELS[self.state]


def last_backups(uuids):
    """{VM's UUID: when its newest ready backup was taken}, a copy elsewhere not counted."""
    ready = Backup.objects.filter(vm_uuid__in=uuids, state=Backup.READY, copy_of=None).order_by()
    return dict(ready.values("vm_uuid").annotate(last=models.Max("created_at")).values_list("vm_uuid", "last"))
