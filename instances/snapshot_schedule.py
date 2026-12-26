"""Snapshots taken by a schedule (SnapshotPolicy), run by the worker about once a minute: each VM's external
snapshot on the chosen days, and its oldest ones beyond those kept deleted. Snapshots taken by hand are left alone."""
import datetime
import logging
import re
from concurrent.futures import ThreadPoolExecutor

from django import forms
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import IntegrityError, close_old_connections, transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, gettext_noop
from libvirt import VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL, libvirtError

from admin.decorators import superuser_only
from computes.models import Compute
from logs.audit import audit
from operations import alerts, claims, jobs
from operations.models import Operation
from operations.utils import safe_text, said, say
from vmbackups.schedule import WINDOW, occurrences
from vrtManager.util import ConnectionFailed

from .chosen import ScopeMixin, scope_of, told
from .models import Instance, SnapshotPolicy, SnapshotRun

logger = logging.getLogger(__name__)

NOT_STARTED = gettext_noop("Not started within 6 hours of its time")
NO_OWNER = gettext_noop("There is no active administrator for its jobs to run as")
WEEKDAYS = [("0", gettext_lazy("Monday")), ("1", gettext_lazy("Tuesday")), ("2", gettext_lazy("Wednesday")),
            ("3", gettext_lazy("Thursday")), ("4", gettext_lazy("Friday")), ("5", gettext_lazy("Saturday")),
            ("6", gettext_lazy("Sunday"))]

_pool = ThreadPoolExecutor(32, thread_name_prefix="molnheim-snapshots")
_tasks = {}  # compute id -> the future of its last pass: a host that hangs holds up its own VMs only


def run(now=None):
    now = now or timezone.now()
    settle()
    work = {}  # compute id -> [(policy id, VM id, day, start) or a run's id to delete]
    for policy in SnapshotPolicy.objects.filter(enabled=True).select_related("tag"):
        vms = list(policy.vms())
        for day, start in occurrences(policy, now):
            if str(day.weekday()) not in policy.weekdays:
                continue
            done = set(policy.runs.filter(day=day).values_list("instance_id", flat=True))
            for vm in vms:
                if vm.pk not in done:
                    if now >= start + WINDOW:
                        _record(policy, vm, day, SnapshotRun.SKIPPED, say(NOT_STARTED))
                    else:
                        work.setdefault(vm.compute_id, []).append((policy.pk, vm.pk, day))
        for vm in vms:
            kept = list(policy.runs.filter(instance=vm, state=SnapshotRun.TAKEN).order_by("-day")[policy.keep:policy.keep + 50])
            if kept:  # the oldest first, one a pass: a VM has one job at a time
                work.setdefault(vm.compute_id, []).append(kept[-1].pk)
    for compute_id, items in work.items():
        task = _tasks.get(compute_id)
        if task is None or task.done():
            _tasks[compute_id] = _pool.submit(_work, items)


def settle():
    """The runs whose job has ended."""
    for row in SnapshotRun.objects.filter(state=SnapshotRun.SUBMITTED).select_related("operation", "policy", "instance"):
        job = row.operation
        if job is not None and job.state not in (Operation.SUCCEEDED, Operation.FAILED, Operation.CANCELLED):
            continue
        row.state = SnapshotRun.TAKEN if job is None or job.state == Operation.SUCCEEDED else SnapshotRun.FAILED
        row.note = [] if row.state == SnapshotRun.TAKEN else job.error or say(gettext_noop("Its job was cancelled"))
        row.save(update_fields=["state", "note"])
    # a year of history; a snapshot that may still be there keeps its row
    SnapshotRun.objects.exclude(state__in=(SnapshotRun.SUBMITTED, SnapshotRun.TAKEN)).filter(
        day__lt=timezone.localdate() - datetime.timedelta(days=365)).delete()


def _record(policy, vm, day, state, note=(), operation=None):
    name = f"auto-{policy.pk}-{day:%Y%m%d}"
    with transaction.atomic():
        _row, made = SnapshotRun.objects.get_or_create(
            policy=policy, instance=vm, day=day, defaults={"name": name, "state": state, "note": list(note), "operation": operation})
        if made and state != SnapshotRun.SUBMITTED:
            alerts.alert(say(gettext_noop("Scheduled snapshot not taken: %(vm)s"), vm=vm.name),
                         say(gettext_noop("The schedule %(schedule)s took no snapshot of %(vm)s on %(day)s: %(reason)s"),
                             schedule=policy.name, vm=vm.name, day=day.isoformat(), reason=list(note)),
                         event="snapshot.failed", vm=vm, path=f"/instances/{vm.pk}/")


def _work(items):
    try:
        for item in items:
            try:
                _take(*item) if isinstance(item, tuple) else _delete(item)
            except (claims.Busy, ConnectionFailed):
                continue  # at a later pass
            except Exception as err:
                logger.error("scheduled snapshot: %s", safe_text(err))
    finally:
        close_old_connections()  # a thread of the pool: its connection is its own


def _take(policy_id, vm_id, day):
    policy = SnapshotPolicy.objects.select_related("owner").filter(pk=policy_id, enabled=True).first()
    vm = policy and policy.vms().filter(pk=vm_id).first()
    if vm is None or policy.runs.filter(instance=vm, day=day).exists():
        return
    if Compute.objects.filter(pk=vm.compute_id, maintenance_since__isnull=False).exists():
        return  # while the window lasts
    user = jobs.standing_in(policy.owner)
    if user is None:
        _record(policy, vm, day, SnapshotRun.FAILED, say(NO_OWNER))
        return
    try:
        op = jobs.submit("snapshot.create", user,
                         {"instance": vm.pk, "name": f"auto-{policy.pk}-{day:%Y%m%d}", "description": policy.name, "external": True},
                         f"snap-{policy.pk}-{vm.pk}-{day:%Y%m%d}", by=jobs.PANEL)
    except (claims.Busy, ConnectionFailed):
        raise
    except (libvirtError, PermissionDenied, jobs.SubmissionConflict) as err:  # it would be refused again
        _record(policy, vm, day, SnapshotRun.FAILED, said(err) if str(err) else say(type(err).__name__))
        return
    _record(policy, vm, day, SnapshotRun.SUBMITTED, operation=op)


def _delete(run_id):
    row = SnapshotRun.objects.select_related("policy__owner", "instance__compute").filter(pk=run_id).first()
    if row is None or (user := jobs.standing_in(row.policy.owner)) is None or row.instance.compute.maintenance:
        return
    if row.name not in row.instance.proxy.instance.snapshotListNames(VIR_DOMAIN_SNAPSHOT_LIST_EXTERNAL):
        row.state = SnapshotRun.DELETED  # by the job below, or by hand
        row.save(update_fields=["state"])
        return
    # one attempt an hour: the same key within it is the same job
    jobs.submit("snapshot.delete", user, {"instance": row.instance_id, "name": row.name},
                f"snap-delete-{row.pk}-{timezone.now():%Y%m%d%H}", by=jobs.PANEL)


class SnapshotPolicyForm(ScopeMixin, forms.ModelForm):
    kind = "snapshot"  # for vm_choice.html
    weekdays = forms.MultipleChoiceField(label=gettext_lazy("Days"), choices=WEEKDAYS, widget=forms.CheckboxSelectMultiple,
                                         initial=[key for key, _label in WEEKDAYS])

    class Meta:
        model = SnapshotPolicy
        fields = ["name", "instances", "tag", "compute", "vm_groups", "time", "weekdays", "keep", "enabled"]
        labels = {"name": gettext_lazy("Name"), "instances": gettext_lazy("VMs"), "tag": gettext_lazy("Tag"), "compute": gettext_lazy("Host"),
                  "time": gettext_lazy("At"), "keep": gettext_lazy("Snapshots kept per VM"), "enabled": gettext_lazy("Enabled")}
        widgets = {"time": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
                   "instances": forms.SelectMultiple(attrs={"data-searchable": "1"})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.scope_fields(self.instance)
        self.fields["instances"].queryset = Instance.objects.filter(is_template=False).select_related("compute").order_by("name")
        self.fields["instances"].label_from_instance = lambda vm: f"{vm.name} ({vm.compute.name})"
        self.fields["keep"].validators += [MinValueValidator(1), MaxValueValidator(30)]
        self.fields["keep"].widget.attrs.update(min=1, max=30)
        self.fields["keep"].help_text = _("The schedule deletes its own older ones; those taken by hand stay.")
        if self.instance.pk:
            self.initial["weekdays"] = list(self.instance.weekdays)

    def clean_weekdays(self):
        return "".join(sorted(self.cleaned_data["weekdays"]))

    def clean(self):
        data = super().clean()
        self.refuse_empty(data, _("Choose the VMs."))
        return data


@superuser_only
def schedules(request):
    rows = list(SnapshotPolicy.objects.select_related("tag", "compute").annotate(
        vm_count=Count("instances", distinct=True),
        kept=Count("runs", filter=Q(runs__state=SnapshotRun.TAKEN), distinct=True)).order_by("name"))
    names = dict(WEEKDAYS)
    for row in rows:
        row.for_whom = told(row, row.vm_count)
        row.now = row.vms().count()
        row.single = scope_of(row) == "instances"
        row.days = "" if len(row.weekdays) == 7 else ", ".join(str(names[day]) for day in row.weekdays)
    return render(request, "instances/snapshot_schedules.html", {"schedules": rows})


@superuser_only
def schedule(request, pk=None):
    row = get_object_or_404(SnapshotPolicy.objects.select_related("owner"), pk=pk) if pk else None
    if row and request.method == "POST" and "delete" in request.POST:
        with audit(request, None, f"Snapshot schedule {row.name}", "delete"):
            row.delete()
        messages.success(request, _("The schedule is deleted; its snapshots stay on the VMs."))
        return redirect("instances:snapshot_schedules")
    initial = None if row else {"instances": [value for value in request.GET.getlist("vm") if re.fullmatch(r"\d{1,18}", value)]}
    form = SnapshotPolicyForm(request.POST or None, instance=row, initial=initial)
    if form.is_valid():
        try:
            with transaction.atomic(), audit(request, None, f"Snapshot schedule {form.cleaned_data['name']}", "change" if row else "add"):
                saved = form.save(commit=False)
                saved.owner = request.user
                saved.save()
                form.save_m2m()
        except IntegrityError:  # another was saved with the name meanwhile
            form.add_error("name", _("Another schedule has this name."))
        else:
            messages.success(request, _("The schedule %(name)s is saved.") % {"name": saved.name})
            return redirect("instances:snapshot_schedules")
    runs = row.runs.select_related("instance", "operation").order_by("-day", "instance__name")[:100] if row else []
    return render(request, "instances/snapshot_schedule.html", {
        "form": form, "schedule": row, "runs": runs, "time_zone": timezone.get_default_timezone_name()})
