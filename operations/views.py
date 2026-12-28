# Modified for Molnheim.
from collections import Counter
from datetime import timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import Error as DatabaseError
from django.db.models import DurationField, ExpressionWrapper, F
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST
from logs.audit import audit
from vrtManager.util import OperationError

from accounts.rights import visible_vms
from computes.models import Compute
from molnheim.build_info import REVISION, VERSION
from vmbackups.models import BackupTarget

from . import claims
from . import jobs as jobs_module
from .api.serializers import OperationSerializer
from .models import Operation, last_seen, worker_gone
from .utils import may_see, said, words

SLOW_STEP = timedelta(seconds=3)  # of a job, that is told apart


def _get(user, pk):
    try:
        return Operation.visible_to(user).get(pk=pk)
    except Operation.DoesNotExist:
        raise Http404 from None


def matching_jobs(qs, user, query):
    """Match the displayed values, including translated titles and local timestamps.
    Keep only matching IDs until pagination, never search hidden host names or job parameters.
    """
    from django.utils.timezone import localtime
    from .templatetags.operations import state_label
    from .utils import shown_label

    terms = query[:200].casefold().split()
    matches = []
    fields = ("kind", "state", "resource_label", "username", "created_at", "started_at", "finished_at")
    # Only request jobs need their action to resolve a display name.
    from django.db.models import Case, CharField, Value, When
    from django.db.models.fields.json import KeyTextTransform

    rows = qs.only(*fields).annotate(
        action_text=Case(When(kind="panel.change", then=KeyTextTransform("action", "result")),
                         default=Value(""), output_field=CharField()),
        request_text=Case(When(kind="panel.change", then=KeyTextTransform("action", "params")),
                          default=Value(""), output_field=CharField()))
    from django.utils.timezone import get_current_timezone
    zone = get_current_timezone()
    labels = {key: str(_(kind.label)) for key, kind in jobs_module.KINDS.items()}
    states = {key: str(state_label(key)) for key in Operation.ACTIVE + Operation.TERMINAL}
    for op in rows.iterator():
        op.result = {"action": op.action_text}
        op.params = {"action": op.request_text}
        label = _(jobs_module.action_of(op)) if op.kind == "panel.change" else labels.get(op.kind, op.kind)
        values = [label, shown_label(op, user), states[op.state]]
        if user.is_superuser:
            values.append(op.username)
        text = " ".join(values).casefold()
        missing = [term for term in terms if term not in text]
        if missing:
            times = " ".join(localtime(t, zone).strftime("%Y-%m-%d %H:%M:%S %Z") if t else "—"
                             for t in (op.created_at, op.started_at, op.finished_at)).casefold()
            if any(term not in times for term in missing):
                continue
        matches.append(op.pk)
    return matches


def jobs(request):
    from django.db.models import Case, Q, When

    qs = Operation.visible_to(request.user)
    tabs = {
        "all": _("All"), "running": _("Running"), "failed": _("Failed"),
        "scheduled": _("Scheduled"), "system": _("System"),
    }
    if not request.user.is_superuser:
        del tabs["system"]  # what the panel does for itself is no user's
    tab = request.GET.get("tab", "all")
    if tab not in tabs:
        tab = "all"
    if tab == "running":
        qs = qs.filter(state__in=Operation.ACTIVE)
    elif tab == "failed":
        qs = qs.filter(state__in=(Operation.FAILED, Operation.UNCERTAIN))
    elif tab == "scheduled":
        qs = qs.filter(Q(submission_key__startswith="schedule-") |
                       (Q(kind="backup.create", params__policy__isnull=False) & ~Q(params__policy=None)))
    elif tab == "system":
        qs = qs.filter(kind="panel.maintenance")
    elif not request.GET.get("kind") and not request.GET.get("q", "").strip():
        qs = qs.exclude(kind="panel.maintenance", state=Operation.SUCCEEDED)
    links = []
    for key, title in tabs.items():
        params = request.GET.copy()
        for field in ("page", "state", "kind"):
            params.pop(field, None)
        params["tab"] = key
        links.append((key, title, params.urlencode()))
    if request.user.is_superuser:
        # the host and the user as typed: the start of the host, any part of the name
        if compute := request.GET.get("compute"):
            qs = qs.filter(resource_label__istartswith=compute)
        if username := request.GET.get("username"):
            qs = qs.filter(username__icontains=username)
    # a state or kind for every user: the VM list sends its owners to their power jobs
    for field in ("state", "kind"):
        if value := request.GET.get(field):
            qs = qs.filter(**{field: value})
    if request.user.is_superuser and (resource := request.GET.get("resource")):
        qs = qs.filter(resource_label__icontains=resource)
    from datetime import date
    for key, lookup in (("from", "created_at__date__gte"), ("until", "created_at__date__lte")):
        if value := request.GET.get(key):
            try:
                qs = qs.filter(**{lookup: date.fromisoformat(value)})
            except ValueError:
                qs = qs.none()
    columns = [("kind", _("Job")), ("resource_label", _("Resource"))]
    if request.user.is_superuser:
        columns.append(("username", _("User")))
    columns.extend([("created_at", _("Created")), ("ran", _("Duration")), ("state", _("State"))])
    sort = request.GET.get("sort", "-created_at")
    if sort not in {prefix + key for key, label in columns for prefix in ("", "-")}:
        sort = "-created_at"
    priority = Case(When(state__in=Operation.ACTIVE, then=0), default=1)
    if sort.endswith("ran"):
        qs = qs.annotate(ran=ExpressionWrapper(F("finished_at") - F("started_at"), DurationField()))
    qs = qs.order_by(priority, sort, "-pk")
    headers = []
    for key, label in columns:
        params = request.GET.copy()
        params.pop("page", None)
        params["sort"] = "-" + key if sort == key else key
        direction = "ascending" if sort == key else "descending" if sort == "-" + key else ""
        headers.append((label, params.urlencode(), direction))
    batch = request.session.get("last_bulk", {})
    progress = None
    if batch and request.GET.get("kind") == batch["kind"]:
        counts = Counter(Operation.visible_to(request.user).filter(pk__in=batch["ids"]).values_list("state", flat=True))
        if counts:
            progress = {"total": sum(counts.values()), "done": sum(counts[s] for s in Operation.TERMINAL),
                        "failed": counts[Operation.FAILED] + counts[Operation.UNCERTAIN]}
    query = request.GET.get("q", "").strip()
    if query:
        page = Paginator(matching_jobs(qs, request.user, query), 50).get_page(request.GET.get("page"))
        page.object_list = list(qs.filter(pk__in=page.object_list))
    else:
        page = Paginator(qs, 50).get_page(request.GET.get("page"))
    link_resources(request.user, page.object_list)
    # the model for its datetimes, the serialized job for its labels
    now = timezone.now()
    for op in page.object_list:
        op.until = op.finished_at or now  # one that runs: so far
    rows = [(op, OperationSerializer(op, context={"request": request}).data) for op in page.object_list]
    seen = last_seen()
    # a job the worker has to start, run or stop, not one a request runs (job_panel.js uses the same rule)
    unavailable = (worker_gone(seen)
                   and Operation.visible_to(request.user).filter(state__in=Operation.ACTIVE)
                   .exclude(worker=Operation.REQUEST).exists())
    return render(request, "operations/jobs.html",
                  {"tab": tab, "tabs": links,
                   "unacknowledged": tab == "failed" and Operation.visible_to(request.user).filter(state=Operation.FAILED, resolution="").exists(), "page": page, "rows": rows, "batch": progress, "worker_last_seen": seen, "worker_unavailable": unavailable,
                   "headers": headers, "sort": sort, "filters": request.GET, "active_states": Operation.ACTIVE,
                   "filtered": bool(query) or any(request.GET.get(field) for field in ("compute", "username", "state", "kind", "resource", "from", "until")),
                   "follow": tab == "running" or any(op.state in Operation.ACTIVE for op in page.object_list) or bool(progress and progress["done"] < progress["total"]),
                   "bytes_kinds": {name for name, kind in jobs_module.KINDS.items() if kind.progress_bytes},
                   "page_query": urlencode({k: v for k, v in request.GET.items() if k != "page"})})


def link_resources(user, ops):
    """Gives each job the page of what it works on (op.resource_url, or None): a VM's for who may
    see the VM (one of a UUID only: a copy on another host has it too); a host's, a backup
    target's, or the Computes page for a bulk migration, for a superuser. A thing gone has none.
    A backup's or a pool's job has none: a restore names the new VM, a pool may be gone."""
    parts = [op.resource.partition(":")[::2] for op in ops]
    named = lambda kind: [rest for each, rest in parts if each == kind]
    vms = visible_vms(user)
    found = list(vms.filter(uuid__in=named("instance")).values_list("uuid", "pk"))
    once = [uuid for uuid, n in Counter(uuid for uuid, _pk in found).items() if n == 1]
    vm_of = {uuid: pk for uuid, pk in found if uuid in once}
    hosts = targets = set()
    if user.is_superuser:
        hosts = {str(pk) for pk in Compute.objects.filter(pk__in=[r for r in named("compute") if r.isdigit()])
                 .values_list("pk", flat=True)}
        targets = {str(pk) for pk in BackupTarget.objects.filter(pk__in=[r for r in named("backup_target") if r.isdigit()])
                   .values_list("pk", flat=True)}
    for op, (kind, rest) in zip(ops, parts):
        op.resource_url = _resource_url(kind, rest, vm_of, hosts, targets, user.is_superuser)


def _resource_url(kind, rest, vm_of, hosts, targets, superuser):
    """The page of a job's resource, kind:rest (operations.claims), among those link_resources found."""
    if kind == "instance" and rest in vm_of:
        return reverse("instances:instance", args=[vm_of[rest]])
    if kind == "compute" and rest in hosts:
        return reverse("overview", args=[rest])
    if kind == "backup_target" and rest in targets:
        return reverse("vmbackups:target", args=[rest])
    if kind == "bulk_migrate" and superuser:
        return reverse("computes")
    return None


def can_retry(user, op):
    return user.is_superuser and op.kind == "backup.verify" and op.state == Operation.FAILED


@require_POST
def retry(request, pk):
    from .claims import Busy
    from .utils import busy_message

    op = _get(request.user, pk)
    if not can_retry(request.user, op):
        raise PermissionDenied
    try:
        # Revalidate the target and take fresh claims like a new verification.
        child = jobs_module.submit(op.kind, request.user, op.params, request.POST.get("submission_key", ""), parent=op)
    except Busy as busy:
        messages.error(request, busy_message(busy, request.user))
    except (jobs_module.SubmissionConflict, OperationError) as err:
        messages.error(request, str(err))
    else:
        return redirect("operations:job", pk=child.pk)
    return redirect("operations:job", pk=pk)


def migration_route(op):
    """What a migration's page tells besides its state: the host it takes the VM from and the one it takes it
    to, where the VM is now, and how it moves."""
    from computes.models import Compute
    from instances.models import Instance

    source, target = op.intent["compute"], op.params["target"]
    hosts = Compute.objects.in_bulk([source, target])

    def host(pk, name):
        return {"pk": pk if pk in hosts else None, "name": name or (hosts[pk].name if pk in hosts else _("Deleted host"))}

    now = Instance.objects.filter(uuid=op.intent["uuid"]).select_related("compute")[:2]
    options = op.params
    if op.intent.get("shut_off"):
        ways = [_("Shut off")]
    elif options.get("live"):
        ways = [_("Live migration")] + [text for key, text in (("autoconverge", _("Auto converge")), ("compress", _("Compressed")))
                                        if options.get(key)]
    else:
        ways = [_("Paused for the transfer")]
    if options.get("unsafe"):
        ways.append(_("Unsafe migration"))
    return {"source": host(source, op.intent.get("source_name") or op.resource_label.rpartition("/")[0]),
            "target": host(target, op.intent.get("target_name")),
            "now": now[0].compute if len(now) == 1 else None,  # on both or neither: the job says so
            "ways": ways, "disks": sorted((options.get("disk_pools") or {}).items())}


def job(request, pk):
    from datetime import datetime
    from .utils import shown_label

    op = _get(request.user, pk)
    link_resources(request.user, [op])
    kind = jobs_module.KINDS.get(op.kind)
    visible = Operation.visible_to(request.user)
    parent = visible.filter(pk=op.parent_id).first() if op.parent_id else None
    children = list(visible.filter(parent=op).order_by("created_at"))
    for child in children:
        child.display = shown_label(child, request.user)
        child.title = _(jobs_module.action_of(child))
    blocker = claims.waited_for(op)
    if blocker is not None:
        blocker.title, blocker.display = _(jobs_module.action_of(blocker)), shown_label(blocker, request.user)
    phases = [(datetime.fromisoformat(stamp), _("Checking backup status") if
               op.kind == "backup.create" and text == jobs_module.WAITING_FOR_RECOVERY else _(text))
              for stamp, text in op.phase_log]
    # each step with when it ended: the next one's begin, or the job's end
    ends = [stamp for stamp, _text in phases[1:]] + [op.finished_at]
    phases = [(stamp, text, end, end is not None and end - stamp >= SLOW_STEP) for (stamp, text), end in zip(phases, ends)]
    slow_host = Compute.objects.filter(pk=op.intent["compute"]).first() if op.kind == "instance.start" and request.user.is_superuser and op.intent.get("compute") \
        and phases and phases[-1][3] else None
    return render(request, "operations/job.html",
                  {"job": OperationSerializer(op, context={"request": request}).data, "op": op,
                   "progress_bytes": kind is not None and kind.progress_bytes,
                   "worker_unavailable": op.state in Operation.ACTIVE and not op.in_request and worker_gone(last_seen()),
                   "waits_for": blocker if blocker is not None and may_see(blocker, request.user) else None,
                   "waits": blocker is not None,
                   "route": migration_route(op) if op.kind == "instance.migrate" and request.user.is_superuser else None,
                   "phases": phases, "slow_host": slow_host, "parent": parent, "children": children, "retry": can_retry(request.user, op),
                   "follow": op.state in Operation.ACTIVE or any(c.state in Operation.ACTIVE for c in children)})


@require_POST
def cancel(request, pk):
    op = _get(request.user, pk)
    try:
        jobs_module.cancel(op.pk, request.user)
    except OperationError as err:
        messages.error(request, words(said(err)))
    return redirect("operations:job", pk=op.pk)


@require_POST
def acknowledge(request, pk=None):
    """One failed job, or every one the user sees, as seen: the red count goes for everyone."""
    from instances.views import get_safe_redirect

    op = _get(request.user, pk) if pk else None
    with audit(request, None, f"Job {op.pk}" if op else "Failed jobs", "acknowledge") as entry:
        count = jobs_module.acknowledge(request.user, op)
        entry.skip = not count
    return get_safe_redirect(request, default=reverse("operations:job", args=[pk]) if pk else reverse("operations:jobs"))


@require_POST
def resolve(request, pk):
    if not request.user.is_superuser:
        raise PermissionDenied
    op = _get(request.user, pk)
    try:
        jobs_module.resolve(op.pk, request.user, request.POST.get("outcome", ""), request.POST.get("note", ""))
    except OperationError as err:
        messages.error(request, words(said(err)))
    return redirect("operations:job", pk=op.pk)


@login_not_required
@never_cache
def healthz(request):
    """For a monitor, without a login: 200 while the database answers and the job worker runs, 503 otherwise."""
    try:
        seen = last_seen()
    except DatabaseError:
        return JsonResponse({"version": VERSION, "commit": REVISION, "database": False, "worker": False}, status=503)
    running = not worker_gone(seen)
    return JsonResponse({"version": VERSION, "commit": REVISION, "database": True, "worker": running, "worker_seen": seen and seen.isoformat()},
                        status=200 if running else 503)
