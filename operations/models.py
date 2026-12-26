"""Long-running operations: the queue, the history and the resources jobs hold
(spec 2026-10-13, sections 1-2). One worker per installation, and fencing for
every write a worker makes. Same host (the same data directory, which holds
the worker's flock): the flock proves the previous holder is gone, so the
lease is taken over at once. Another host: only after a stale heartbeat."""

import math
import uuid
from contextlib import contextmanager
from datetime import timedelta

from django.conf import settings
from django.db import models, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from molnheim.sealed import SealedField, SealedJSONField

TAKEOVER_AFTER = timedelta(minutes=2)


SPEED_OVER = 60  # seconds: how far back progress_speed looks, about


class Operation(models.Model):
    QUEUED = "queued"
    RUNNING = "running"
    CANCELLING = "cancelling"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNCERTAIN = "uncertain"
    ACTIVE = (QUEUED, RUNNING, CANCELLING)
    TERMINAL = (SUCCEEDED, FAILED, CANCELLED, UNCERTAIN)
    STATES = [(s, s) for s in ACTIVE + TERMINAL]
    ACKNOWLEDGED = "acknowledged"  # the resolution of a failed job a user has seen
    RETRIED = "retried"  # of one that another job was started for by itself
    REQUEST = "request"  # the worker of a job a request runs

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=64, db_index=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="operations")
    username = models.CharField(max_length=150)  # kept when the user is deleted
    client_ip = models.GenericIPAddressField(null=True)  # of the submission, for the job's Logs rows
    submission_key = models.CharField(max_length=64)
    resource = models.CharField(max_length=255, db_index=True)  # the page that shows the job
    # the job that started this one (a bulk migration's migrations): its page shows that one only
    parent = models.ForeignKey("self", null=True, on_delete=models.SET_NULL, related_name="children")
    resource_label = models.CharField(max_length=255)
    state = models.CharField(max_length=16, choices=STATES, default=QUEUED, db_index=True)
    params = models.JSONField(default=dict)
    intent = models.JSONField(default=dict)  # plan facts, then what run is about to change
    # set with the intent committed right before the first libvirt effect:
    # recovery fails a job without it, it never reached libvirt
    effects_started = models.BooleanField(default=False)
    phase = models.CharField(max_length=255, blank=True)
    phase_log = models.JSONField(default=list, editable=False)

    def speed_after(self, done, now):
        """progress_speed once done is read at now, SPEED_OVER seconds weighing most of it; None at the first reading."""
        if self.progress_at is None or self.progress_done is None or done < self.progress_done:
            return None
        passed = (now - self.progress_at).total_seconds()
        if passed <= 0:
            return self.progress_speed
        latest = (done - self.progress_done) / passed
        if self.progress_speed is None:
            return latest
        weight = 1 - math.exp(-passed / SPEED_OVER)
        return weight * latest + (1 - weight) * self.progress_speed

    @staticmethod
    def track_phase(query, fields):
        """Called inside the worker fence. Keep repeated progress samples out of the log."""
        if not fields.get("phase"):
            return
        history = query.values_list("phase_log", flat=True).first()
        if history is not None and (not history or history[-1][1] != fields["phase"]):
            fields["phase_log"] = history[-99:] + [[timezone.now().isoformat(), fields["phase"]]]

    progress_at = models.DateTimeField(null=True, editable=False)
    progress_done = models.BigIntegerField(null=True)
    progress_total = models.BigIntegerField(null=True)
    progress_speed = models.FloatField(null=True, editable=False)  # a second, over about the last minute (speed_after)
    result = models.JSONField(default=dict)
    error = models.JSONField(default=list)  # messages (operations.utils.say), shown in the reader's language
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)
    heartbeat_at = models.DateTimeField(null=True)
    # identity of the owning worker; REQUEST for a job a request runs, which the worker never claims or recovers
    worker = models.CharField(max_length=128, blank=True)
    time_limit = models.PositiveIntegerField(null=True)  # seconds, fixed at admission
    cancel_requested = models.BooleanField(default=False)
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    resolved_at = models.DateTimeField(null=True)
    resolution = models.CharField(max_length=16, blank=True)
    resolution_note = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["-finished_at", "-id"], name="operation_recent_end")]
        constraints = [models.UniqueConstraint(fields=["user", "submission_key"], name="unique_submission")]

    @classmethod
    def visible_to(cls, user):
        """The jobs a user sees: all for a superuser, their own for others."""
        return cls.objects.all() if user.is_superuser else cls.objects.filter(user=user)

    def __str__(self):
        return f"{self.kind} {self.id}"

    @property
    def in_request(self):
        return self.worker == Operation.REQUEST


class Claim(models.Model):
    SHARED = "shared"
    EXCLUSIVE = "exclusive"

    operation = models.ForeignKey(Operation, null=True, on_delete=models.CASCADE, related_name="claims")
    resource = models.TextField(db_index=True)  # a volume's key holds its pool's and file's names
    mode = models.CharField(max_length=9, choices=[(SHARED, SHARED), (EXCLUSIVE, EXCLUSIVE)])
    holder = models.CharField(max_length=128, blank=True)  # transient: host:pid:thread
    expires_at = models.DateTimeField(null=True)  # transient only
    created_at = models.DateTimeField(auto_now_add=True)


class WorkerLease(models.Model):
    name = models.CharField(primary_key=True, max_length=16, default="worker")
    holder = models.CharField(max_length=128)
    host = models.CharField(max_length=255)
    heartbeat_at = models.DateTimeField()


class LeaseLost(Exception):
    """This worker no longer holds the lease or owns the job."""


def acquire(holder, host):
    now = timezone.now()
    with transaction.atomic():
        lease, created = WorkerLease.objects.select_for_update().get_or_create(
            name="worker", defaults={"holder": holder, "host": host, "heartbeat_at": now}
        )
        if created or lease.holder == holder:
            return True
        if lease.host == host or lease.heartbeat_at < now - TAKEOVER_AFTER:
            WorkerLease.objects.filter(name="worker").update(holder=holder, host=host, heartbeat_at=now)
            return True
    return False


def renew(holder):
    return bool(WorkerLease.objects.filter(name="worker", holder=holder).update(heartbeat_at=timezone.now()))


def last_seen():
    lease = WorkerLease.objects.filter(name="worker").first()
    return lease.heartbeat_at if lease else None


# a worker whose heartbeat is older is not running (the Jobs page and the job panel say so)
WORKER_GONE_AFTER = timedelta(seconds=60)


def worker_gone(seen):
    """By the server's clock, not the browser's: one set two minutes ahead
    took a running worker for gone."""
    return seen is None or timezone.now() - seen > WORKER_GONE_AFTER


@contextmanager
def fenced(holder):
    """A transaction in which holder still holds the lease; a takeover locks
    the same row, so it waits for this transaction or makes it fail."""
    with transaction.atomic():
        if not WorkerLease.objects.select_for_update().filter(name="worker", holder=holder).exists():
            raise LeaseLost(holder)
        yield


class NotifyTarget(models.Model):
    """Where the panel sends its events (operations.notify), and which of them (operations.events)."""
    KINDS = [("rocketchat", _("Rocket.Chat")), ("webhook", _("Webhook")), ("email", _("E-mail")), ("syslog", _("Syslog")), ("snmp", _("SNMP traps")), ("browser", _("Browsers and phones"))]

    name = models.CharField(_("Name"), max_length=64, unique=True)
    kind = models.CharField(max_length=16, choices=KINDS, editable=False)
    enabled = models.BooleanField(_("Enabled"), default=True)
    config = SealedJSONField(default=dict)  # of its kind (notify_forms); has secrets: never shown again, nor logged
    events = models.JSONField(default=list)
    known = models.JSONField(default=list)  # the events there were when they were last chosen; none: all of today's
    recoveries = models.BooleanField(_("Also tell when a problem is over"), default=True)
    repeat = models.PositiveIntegerField(_("Not the same again within (minutes)"), default=15)
    clusters = models.ManyToManyField("computes.Cluster", blank=True, related_name="+")  # none: every host and what is of no host
    tags = models.JSONField(default=list)  # of the VMs; none: every VM
    language = models.CharField(_("Language"), max_length=12, blank=True, default="")
    address = models.CharField(_("Address of the panel in links"), max_length=300, blank=True, default="")
    # between the two, in the panel's time zone, only what is critical is sent; the rest at the end of it
    quiet_from = models.TimeField(_("Quiet from"), null=True, blank=True)
    quiet_to = models.TimeField(_("Quiet until"), null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    @property
    def new_events(self):
        """The events that came since the target's were chosen, and that a new target has: [slug]."""
        from .events import USUAL

        return [slug for slug in USUAL if self.known and slug not in self.known and slug not in self.events]

    def quiet_at(self, moment):
        """Whether the moment is in the target's quiet hours, which may go past midnight."""
        if not (self.quiet_from and self.quiet_to):
            return False
        clock = timezone.localtime(moment).time()
        if self.quiet_from < self.quiet_to:
            return self.quiet_from <= clock < self.quiet_to
        return clock >= self.quiet_from or clock < self.quiet_to


class Alert(models.Model):
    """An event the panel told of (operations.alerts), kept while it is sent and for its history."""

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    subject = models.JSONField()  # messages (operations.utils.say)
    text = models.JSONField()
    event = models.CharField(max_length=32, default="job.failed", db_index=True)  # of operations.events
    level = models.CharField(max_length=10, default="warning")
    resolved = models.BooleanField(default=False)  # it is over
    host = models.CharField(max_length=255, blank=True, default="")
    vm = models.CharField(max_length=255, blank=True, default="")
    uuid = models.CharField(max_length=36, blank=True, default="")
    username = models.CharField(max_length=150, blank=True, default="")
    path = models.CharField(max_length=255, blank=True, default="")  # of the page that tells more


class Delivery(models.Model):
    """An alert on its way to a target, or there."""

    alert = models.ForeignKey(Alert, on_delete=models.CASCADE, related_name="deliveries")
    target = models.ForeignKey(NotifyTarget, on_delete=models.CASCADE, related_name="deliveries")
    sent_at = models.DateTimeField(null=True)
    tries = models.PositiveSmallIntegerField(default=0)
    error = models.TextField(blank=True)  # the last try's

    class Meta:
        indexes = [models.Index(fields=["sent_at", "tries"], name="delivery_waiting")]


class PushDevice(models.Model):
    """A browser or phone a user turned notifications on in (operations.webpush)."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="push_devices")
    endpoint = models.CharField(max_length=1000, unique=True)
    p256dh = models.CharField(max_length=120)
    auth = SealedField(max_length=40)
    name = models.CharField(max_length=60)
    origin = models.CharField(max_length=300)  # the panel's address there
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["at"]
