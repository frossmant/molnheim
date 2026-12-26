# Modified for Molnheim.
"""The contract every kind of job follows (spec section 5), the kinds by name
(filled by each app's jobs.py via register) and the context a running job
reports through. Submitting, cancelling, finishing and resolving jobs (spec
sections 2-5)."""

import logging
from contextlib import contextmanager
from uuid import uuid4
import re
from dataclasses import dataclass, field
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, Q, Value
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.translation import gettext, gettext_noop

from logs.audit import write
from vrtManager.util import OperationError
from molnheim.log_context import request_ip

from . import alerts, claims, events, utils
from .models import Claim, LeaseLost, Operation, fenced

logger = logging.getLogger(__name__)

KINDS = {}

SUBMISSION_KEY_TTL = timedelta(hours=24)
KEY_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")


@dataclass
class Plan:
    claims: dict
    resource: str
    label: str
    intent: dict = field(default_factory=dict)
    # claims, exclusive or limited (Kind.limits), whose holder the job waits for in the queue rather than be refused.
    # While it waits it holds neither kind; the worker takes them as it starts the job (claims.take_waited)
    queue_on: frozenset = frozenset()


@dataclass
class Outcome:
    """What a run or an inspection decided. RUNNING: libvirt still works;
    stalled: its work reports nothing left to do but does not end;
    progress: (done, total) of that work, when libvirt tells."""

    state: str
    result: dict = field(default_factory=dict)
    error: list = field(default_factory=list)  # messages (utils.say)
    phase: str = ""
    stalled: bool = False
    progress: tuple | None = None


class Cancelled(Exception):
    """Raised by a kind's run when a cancel stopped its work."""


def get_kind(name):
    return KINDS[name]


WAITING_FOR_RECOVERY = gettext_noop("Waiting for recovery")


def action_of(op):
    if op.kind == "panel.change":
        action = op.result.get("action") or op.params.get("action") or ""
        subject = op.resource_label.partition(" ")[0].lower()
        if action.startswith("rename to ") and subject in ("organization", "site", "cluster", "inventory"):
            return f"Rename {subject}"
        if action.startswith("group "):
            return "Move virtual machine"
        for prefix in ("create organization", "create site", "create cluster", "create group",
                       "move group", "rename group", "move cluster", "delete organization", "delete cluster",
                       "set default cluster", "verify backup", "delete backup", "remove group"):
            if action == prefix or action.startswith(prefix + " "):
                return "Delete group" if prefix == "remove group" else prefix.capitalize()
        if subject == "host" and action.startswith(("move ", "remove from ")):
            return "Move host"
        if action.startswith("save placement "):
            return "Save placement"
        if action.startswith("placement "):
            return "Change placement rule"
        if action.startswith("Daily backup "):
            return "Change backup schedule"
        return action or label_of(op.kind)
    return label_of(op.kind)


def label_of(name):
    kind = KINDS.get(name)
    return kind.label if kind is not None else name


def register(cls):
    KINDS[cls.name] = cls()
    return cls


PERIODIC = []


def register_periodic(fn):
    """A task of an app (its jobs.py) that the worker runs about once a
    minute, apart from the jobs: one pass of all such tasks at a time."""
    PERIODIC.append(fn)
    return fn


class Kind:
    name = ""
    label = ""
    cancellable = False
    time_limit = None
    runs_in_request = False  # its requests run it: admitted running, never the worker's
    progress_bytes = False  # progress counts bytes: the job page shows sizes

    def normalize(self, raw):
        """Plain, allowlisted values from the request, without libvirt."""
        raise NotImplementedError

    def validate(self, user, params):
        """In the request: permissions and libvirt state. Raise to refuse."""

    def plan(self, user, params):
        raise NotImplementedError

    def limits(self, params):
        """{key: n}: a shared claim of the job on key is admitted beside at most n - 1 others."""
        return {}

    def precheck(self, op, ctx):
        """In the worker, before any effect: permission and state again."""

    def run(self, op, ctx):
        raise NotImplementedError

    def progress(self, op):
        return None

    def cancel(self, op):
        raise NotImplementedError

    def tried_again(self, op):
        """When what failed is tried again by itself, for the notice of its failure; None when it is not."""
        return None

    def reconcile(self, op):
        raise NotImplementedError

    def expire(self, op):
        """Called on every housekeeping pass for an active job a request runs;
        the kind decides whether the job is idle and ends it if so."""

    def log_entry(self, op, state):
        """(host, instance, instance UUID, message) of the Logs row written
        with each end of the job (in the same transaction) and with a cancel
        asked while it runs (state CANCELLING); its host, instance
        and UUID also go on the row of a resolution. None: no row."""
        return None


class Context:
    def __init__(self, op, worker):
        self.op = op
        self.worker = worker
        self.effects_started = False

    def _write(self, **fields):
        with fenced(self.worker.identity):
            query = Operation.objects.filter(pk=self.op.pk, worker=self.worker.identity)
            Operation.track_phase(query, fields)
            if not query.update(**fields):
                raise LeaseLost("the job is no longer this worker's")
        for name, value in fields.items():
            setattr(self.op, name, value)

    def record_intent(self, **values):
        """Commit what run is about to change; the first libvirt effect may
        follow only after this returns."""
        self._write(intent={**self.op.intent, **values}, effects_started=True)
        self.effects_started = True

    def note(self, **values):
        """Commit what other jobs read of this one, before any effect."""
        self._write(intent={**self.op.intent, **values})

    def set_phase(self, text):
        self._write(phase=utils.safe_text(text)[:255])


class SubmissionConflict(Exception):
    """A submission key reused for another request."""


def _existing(user, key, kind_name, params):
    op = Operation.objects.filter(user=user, submission_key=key).first()
    if op is None:
        return None
    if op.created_at < timezone.now() - SUBMISSION_KEY_TTL:
        Operation.objects.filter(pk=op.pk).update(submission_key=f"expired:{op.pk.hex}")
        return None
    if op.kind != kind_name or op.params != params:
        raise SubmissionConflict(gettext("This form was already submitted for another request; reload the page"))
    return op


PANEL = "Molnheim"  # who a job is by that the panel starts by itself


def standing_in(user):
    """Whom the jobs of a schedule run as: the administrator who saved it, else, when that account is gone, off or no longer one, the first there is.
    None only when the panel has no administrator."""
    if user is not None and user.is_active and user.is_superuser:
        return user
    return get_user_model().objects.filter(is_superuser=True, is_active=True).order_by("pk").first()


def submit(kind_name, user, raw_params, submission_key, parent=None, by=""):
    """by: who it is told to be by, when it is not the user (PANEL)."""
    if not KEY_RE.fullmatch(submission_key or ""):
        raise OperationError(gettext_noop("The form has no valid submission key; reload the page"))
    kind = get_kind(kind_name)
    params = kind.normalize(raw_params)
    utils.check_params(params)
    if (op := _existing(user, submission_key, kind.name, params)) is not None:
        return op
    lock = f"submission:{user.pk}:{submission_key}"
    try:
        kind.validate(user, params)
        plan = kind.plan(user, params)
    except Exception:
        # a concurrent duplicate may have been admitted (and even run) meanwhile
        with transaction.atomic():
            claims.serialize([lock])
            if (op := _existing(user, submission_key, kind.name, params)) is not None:
                return op
        raise
    op = Operation(
        kind=kind.name, user=user, username=by or user.username, submission_key=submission_key,
        resource=plan.resource, resource_label=plan.label[:255], params=params, intent=plan.intent, parent=parent,
        time_limit=kind.time_limit, client_ip=_client_ip(),
    )
    if kind.runs_in_request:
        now = timezone.now()
        op.state, op.started_at, op.heartbeat_at, op.worker = Operation.RUNNING, now, now, Operation.REQUEST
    return claims.admit_job(
        op, plan.claims,
        existing=lambda: _existing(user, submission_key, kind.name, params),
        extra_locks=[lock],
        queue_on=plan.queue_on, limits=kind.limits(params),
    )


def cancel(op_id, user):
    with transaction.atomic():
        op = Operation.objects.select_for_update().get(pk=op_id)
        if not utils.may_see(op, user):
            raise PermissionDenied
        # read before the update below; a repeated cancel retries the request job's stop
        request_job = op.in_request and op.state in (Operation.RUNNING, Operation.CANCELLING)
        if op.state == Operation.QUEUED:
            Operation.objects.filter(pk=op.pk).update(state=Operation.CANCELLED, finished_at=timezone.now())
            Claim.objects.filter(operation=op).delete()
            if (entry := _entry(op, Operation.CANCELLED)) is not None:
                _log(user.username, *entry, None, _client_ip())  # an administrator may cancel another's job
        elif op.state == Operation.RUNNING:
            if not get_kind(op.kind).cancellable:
                raise OperationError(gettext_noop("This job cannot be cancelled once it has started"))
            Operation.objects.filter(pk=op.pk).update(state=Operation.CANCELLING, cancel_requested=True)
            # who asked; the job's end row comes when it stops
            if (entry := _entry(op, Operation.CANCELLING)) is not None:
                _log(user.username, *entry, None, _client_ip())
        elif op.state != Operation.CANCELLING:
            raise OperationError(gettext_noop("The job has already ended"))
    op.refresh_from_db()
    if request_job:  # no worker signals it: the request stops it
        get_kind(op.kind).cancel(op)
        op.refresh_from_db()
    return op


def _entry(op, state):
    """The kind's log entry; one that cannot be computed is logged and skipped, so it never undoes the job."""
    try:
        return get_kind(op.kind).log_entry(op, state)
    except Exception:
        logging.getLogger("logs.audit").exception("log entry of job %s not computed", op.pk)
        return None


def _log(user, host, instance, uuid, message, success, ip=None):
    write(str(user), str(host), str(instance), utils.safe_text(message), success, ip, str(uuid))


def _client_ip():
    """The address of the web request this runs in; None in the worker."""
    return request_ip.get()


def finish(op, outcome, *, worker=None):
    """Terminal state, claims and history together, once. With a worker,
    only while it holds the lease and owns the job. Uncertain keeps the claims."""
    with fenced(worker.identity) if worker is not None else transaction.atomic():
        q = Operation.objects.filter(pk=op.pk, state__in=Operation.ACTIVE)
        if worker is not None:
            q = q.filter(worker=worker.identity)
        # success clears the phase and completes the progress; another end keeps the last ones
        done = outcome.state == Operation.SUCCEEDED
        if not q.update(state=outcome.state, result=outcome.result, error=outcome.error,
                        phase=Value(outcome.phase[:255]) if outcome.phase else ("" if done else F("phase")),
                        progress_done=Coalesce(F("progress_total"), F("progress_done")) if done else F("progress_done"),
                        finished_at=timezone.now()):
            return False
        if outcome.state != Operation.UNCERTAIN:
            Claim.objects.filter(operation=op).delete()
        if (entry := _entry(op, outcome.state)) is not None:
            _log(op.username, *entry, {Operation.SUCCEEDED: True, Operation.FAILED: False}.get(outcome.state),
                 op.client_ip)
        _alert(op, outcome)
    logger.info("job %s %s: %s", op.pk, op.kind, outcome.state)
    op.refresh_from_db()
    return True


def _alert(op, outcome):
    """Tells the notification targets of a job's end, as the event its kind is (operations.events)."""
    if outcome.state == Operation.CANCELLED:
        return
    request, done = op.kind in events.REQUESTS, outcome.state == Operation.SUCCEEDED
    if outcome.state == Operation.UNCERTAIN:
        event = "job.uncertain"
    elif op.kind == "panel.change":
        event = events.of_change(op.resource, op.params.get("action", "")) if done else None
    elif done:
        event = events.DONE.get(op.kind)
    else:
        event = None if request else events.FAILED.get(op.kind, "job.failed")
    if event is None or not alerts.wanted(event):
        return
    # stored messages, each kept, or text as it is
    error = [m if isinstance(m, dict) and "text" in m else utils.say(utils.safe_text(m))[0]
             for m in (outcome.error if isinstance(outcome.error, list) else [outcome.error] if outcome.error else [])] \
        or utils.say(gettext_noop("No reason was given"))
    about = _about(op)
    if op.kind == "panel.change":
        # what was changed is in the log's English, as there
        alerts.alert(utils.say("%(event)s: %(resource)s", event=utils.say(events.EVENTS[event].name), resource=op.resource_label),
                     utils.say("%(action)s", action=outcome.result.get("action") or op.params.get("action", "")), event=event, **about)
        return
    # the kind's label a message: translated when the notice is sent
    job = utils.say(gettext_noop("%(kind)s: %(resource)s"), kind=utils.say(label_of(op.kind)), resource=op.resource_label) \
        if op.resource_label else utils.say(label_of(op.kind))
    if outcome.state == Operation.UNCERTAIN:
        subject = utils.say(gettext_noop("Job ended uncertain: %(job)s"), job=job)
        text = utils.say(gettext_noop("Job #%(id)s (%(job)s) ended uncertain; it keeps what it holds until a "
                                      "superuser resolves it on its page. %(error)s"), id=op.pk, job=job, error=error)
    elif not done:
        subject = utils.say(gettext_noop("Job failed: %(job)s"), job=job)
        text = utils.say(gettext_noop("Job #%(id)s (%(job)s) failed: %(error)s"), id=op.pk, job=job, error=error)
        op.refresh_from_db(fields=["state", "finished_at"])
        if at := get_kind(op.kind).tried_again(op):
            text = [*text, *utils.say(gettext_noop("It is tried again at %(time)s."), time=timezone.localtime(at).strftime("%H:%M"))]
    else:
        subject = utils.say("%(event)s: %(resource)s", event=utils.say(events.EVENTS[event].name), resource=about["vm_name"] or op.resource_label)
        text = utils.say("%(job)s", job=job)
        if event == "vm.migrated":
            text = utils.say(gettext_noop("%(vm)s moved from %(source)s to %(target)s."), vm=about["vm_name"], **_hosts_of(op))
        if warning := outcome.result.get("warning"):
            text = [*text, *(warning if isinstance(warning, list) else utils.say(warning))]
    alerts.alert(subject, text, event=event, **about)


def _hosts_of(op):
    from computes.models import Compute

    names = Compute.objects.in_bulk([pk for pk in (op.intent.get("compute"), op.params.get("target")) if isinstance(pk, int)])
    return {"source": op.intent.get("source_name") or getattr(names.get(op.intent.get("compute")), "name", "?"),
            "target": op.intent.get("target_name") or getattr(names.get(op.params.get("target")), "name", "?")}


def _about(op):
    """What a job is of, as alerts.alert takes it: its VM or host while the panel has it, their names else."""
    from computes.models import Compute
    from instances.models import Instance

    kind, _sep, key = op.resource.partition(":")
    uuid = str(op.intent.get("uuid") or (key if kind == "instance" else ""))
    vm = Instance.objects.filter(uuid=uuid).select_related("compute").first() if uuid else None
    pk = key if kind == "compute" else op.intent.get("compute")
    compute = Compute.objects.filter(pk=pk).first() if str(pk).isdecimal() else None
    host, _sep, name = op.resource_label.rpartition("/")
    return {"vm": vm, "compute": compute if vm is None else None, "user": op.username, "path": f"/jobs/{op.pk}/",
            "host": host, "uuid": uuid, "vm_name": vm.name if vm else name.removeprefix("VM ") if uuid else ""}


def acknowledge(user, op=None):
    """Mark a failed job as seen, with the failed jobs it started; without op every one the user sees. The job
    stays failed, but is counted as failing no more, for anyone. How many it marked."""
    failed = Operation.visible_to(user).filter(state=Operation.FAILED, resolution="")
    if op is not None:
        failed = failed.filter(Q(pk=op.pk) | Q(parent=op))
    return failed.update(resolution=Operation.ACKNOWLEDGED, resolved_by=user, resolved_at=timezone.now())


def resolve(op_id, user, outcome_state, note):
    if not user.is_superuser:
        raise PermissionDenied
    if outcome_state not in (Operation.SUCCEEDED, Operation.FAILED):
        raise OperationError(gettext_noop("Choose succeeded or failed"))
    note = note.strip()
    if not note:
        raise OperationError(gettext_noop("Write a note on what was checked"))
    with transaction.atomic():
        op = Operation.objects.select_for_update().get(pk=op_id)
        if op.state != Operation.UNCERTAIN:
            raise OperationError(gettext_noop("Only an uncertain job can be resolved"))
        Operation.objects.filter(pk=op.pk).update(state=outcome_state, resolution=outcome_state,
                                                  resolution_note=note, resolved_by=user, resolved_at=timezone.now())
        Claim.objects.filter(operation=op).delete()
        # the host, VM and UUID columns of the kind's own entries, so the VM's log shows it;
        # a kind without entries (a migration) still names its VM by the UUID in its intent
        entry = _entry(op, outcome_state)
        host, instance, uuid = entry[:3] if entry is not None else ("-", op.resource_label, op.intent.get("uuid", ""))
        _log(user.username, host, instance, uuid, f"Job {op.pk} resolved as {outcome_state}: {note}",
             outcome_state == Operation.SUCCEEDED, _client_ip())
    op.refresh_from_db()
    return op


def remember_job(request, op):
    """The resource page's panel shows this job even if it ends before the first poll."""
    entries = request.session.get("operations_shown", [])
    request.session["operations_shown"] = [*entries, {"resource": op.resource, "id": str(op.pk)}][-20:]


def take_remembered(request, resource):
    """The ids remembered for resource; the other resources' entries stay."""
    entries = request.session.get("operations_shown", [])
    taken = [e["id"] for e in entries if e["resource"] == resource]
    if taken:  # untouched otherwise: no session write on every page view
        request.session["operations_shown"] = [e for e in entries if e["resource"] != resource]
    return taken


register_periodic(alerts.send)


@register
class RequestChange(Kind):
    """Synchronous mutations retain their existing resource locks and authorization."""
    name = "panel.change"
    label = gettext_noop("Change")
    runs_in_request = True

    def normalize(self, raw):
        return {key: raw[key] for key in ("resource", "label", "action")}

    def plan(self, user, params):
        return Plan({}, params["resource"], params["label"])

    def expire(self, op):
        if op.started_at and op.started_at < timezone.now() - timedelta(hours=1):
            finish(op, Outcome(Operation.UNCERTAIN, error=utils.say(
                gettext_noop("No completion was recorded. Verify the resource before retrying."))))


@register
class InventorySync(RequestChange):
    # Ownership changes have their own per-VM audit rows.
    name = "panel.inventory"
    label = gettext_noop("Reconcile VM inventory")


@register
class Maintenance(RequestChange):
    name = "panel.maintenance"
    label = gettext_noop("Maintenance")

    def log_entry(self, op, state):
        if op.params.get("routine") and state == Operation.SUCCEEDED:
            return None  # every task of the worker, every minute: millions of rows a year
        return "-", "", "", f"{op.resource_label} ({op.pk}) {state}"


@register
class PanelBackup(Maintenance):
    name = "panel.backup"
    label = gettext_noop("Panel backup")

    def expire(self, op):
        # The backup command holds the file lock during the entire copy.
        if not op.phase:
            return super().expire(op)
        if op.phase != "Waiting for backup timer" or op.created_at >= timezone.now() - timedelta(minutes=15):
            return
        from appsettings.models import PanelBackup as Schedule
        with transaction.atomic():
            if Schedule.objects.filter(job_id=op.pk, requested=True).update(requested=False, status="failed"):
                finish(op, Outcome(Operation.FAILED, error=utils.say(gettext_noop("Backup timer did not start."))))


def start_system(label, *, kind="panel.maintenance", phase="", actor=None, ip=None, routine=False):
    """The timer or command owns execution, so a worker must never pick it up."""
    now = timezone.now()
    return Operation.objects.create(
        kind=kind, resource=kind, resource_label=label, user=actor,
        username=actor.get_username() if actor else "Molnheim (system)", client_ip=ip,
        submission_key=uuid4().hex, state=Operation.RUNNING, worker=Operation.REQUEST,
        started_at=now, heartbeat_at=now, phase=phase, params={"routine": True} if routine else {})


def fail_system(op, exc):
    # External commands may include credentials and filesystem paths in their errors.
    finish(op, Outcome(Operation.FAILED, error=utils.say(
        gettext_noop("Task failed (%(error)s). Check the application logs."), error=type(exc).__name__)))


def drop_older_successes(op):
    """A routine task's job replaces its earlier successes; failures stay for JOB_RETENTION_DAYS.
    At most 500 a pass, as housekeeping: an installation may hold a month of them."""
    older = Operation.objects.filter(kind=op.kind, resource_label=op.resource_label, state=Operation.SUCCEEDED,
                                     worker=Operation.REQUEST).exclude(pk=op.pk)
    Operation.objects.filter(pk__in=list(older.order_by().values_list("pk", flat=True)[:500])).delete()


@contextmanager
def system_run(label, *, kind="panel.maintenance", routine=False):
    """routine: a task that runs every minute. Only its last success is kept, without a Logs row."""
    op = start_system(label, kind=kind, routine=routine)
    try:
        yield op
    except Exception as exc:
        fail_system(op, exc)
        raise
    else:
        if op.state == Operation.RUNNING:
            finish(op, Outcome(Operation.SUCCEEDED, result=op.result))
            if routine:
                drop_older_successes(op)
