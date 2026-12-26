# Modified for Molnheim.
import datetime
import re
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.conf import settings
from django.core.paginator import Paginator
from django.db.models import Count, F, Q
from django.http import JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop
from libvirt import libvirtError
from lxml import etree

from admin.decorators import superuser_only
from computes import inventory as fleet_tree
from computes.models import Cluster, Compute
from instances.chosen import scope_of, told
from instances.activity import percent_done
from instances.jobs import unprotected
from instances.models import Instance
from instances.views import get_instance
from logs.audit import audit
from operations import claims, jobs
from operations.models import Claim, Operation
from operations.utils import busy_message, concurrency, words
from molnheim.middleware import error_text, same_origin_referer
from vrtManager.backup import pool_space, target_pool
from vrtManager.connection import wvmConnect
from vrtManager.util import OperationError

from . import files
from .forms import PolicyForm, RestoreDiskForm, RestoreForm, TargetLimitForm, TargetPoolForm
from .jobs import _over_names, _over_plan, _proxy, _vm_pool
from .models import Backup, BackupPolicy, BackupRun, BackupTarget
from .utils import inside_vm_pool, pending_deletes, targets_by_host


def _may_restore(user, backup):
    """A superuser; or a VM owner with the backup permission who may change
    the backup's VM, on a target open to VM owners (the jobs check again)."""
    if user.is_superuser:
        return
    if backup.instance_id is None or not backup.target.owners:
        raise PermissionDenied
    get_instance(user, backup.instance_id, perm_type="backup")


def connect(compute):
    return wvmConnect(compute.hostname, compute.login, compute.type)


@superuser_only
def targets(request):
    rows = BackupTarget.objects.annotate(backup_count=Count("backups")).prefetch_related("pools__compute").order_by("name")
    return render(request, "vmbackups/targets.html", {"targets": rows})


@superuser_only
def target_new(request):
    """A new backup target, with its first host's storage pool."""
    form = TargetPoolForm(request.POST or None)
    if "cluster_id" in request.GET:
        cluster = get_object_or_404(Cluster, pk=request.GET["cluster_id"])
        ids = [host.pk for host in Compute.objects.prefetch_related("tags") if cluster.contains(host)]
        form.fields["compute"].queryset = Compute.objects.filter(pk__in=ids)
    if form.is_valid():
        data = form.cleaned_data
        try:
            with audit(request, data["compute"], f"Backup target {data['pool']}", f"add with storage pool {data['pool']}"):
                pool = target_pool(connect(data["compute"]), data["pool"])
                with transaction.atomic():
                    target, created = BackupTarget.objects.get_or_create(name=data["pool"])
                    if not created:
                        raise OperationError(gettext_noop("A backup target with this name exists"))
                    target.pools.create(compute=data["compute"], pool=data["pool"], pool_uuid=pool.UUIDString())
        except libvirtError as err:
            form.add_error("pool", str(err))
        else:
            messages.success(request, _("Backup target %(name)s is added.") % {"name": target.name})
            return redirect("vmbackups:target", target.id)
    return render(request, "vmbackups/target_new.html", {"form": form})


def pool_state(row):
    """A target's pool on its compute as the page shows it: its space and
    whether another pool holds it, or why it cannot be read."""
    try:
        conn = connect(row.compute)
        pool = target_pool(conn, row.pool, row.pool_uuid)
        return {"row": row, "space": pool_space(pool), "inside": inside_vm_pool(conn, pool)}
    except libvirtError as err:
        return {"row": row, "error": str(err)}


def _change_target(request, target, subject, form):
    """Deletes the target, removes or adds a pool of it, as the form asks;
    the page to go to, or None to show the add form's errors."""
    if target.clusterstorage_set.exists():
        messages.error(request, _("Manage this backup pool in Cluster Storage."))
        return redirect("vmbackups:target", target.id)
    if "delete" in request.POST:
        if target.backups.exists():
            messages.error(request, _("Backup target %(target)s has backups; delete them first") % {"target": target.name})
            return redirect("vmbackups:target", target.id)
        if target.policies.exists():
            messages.error(request, _("Backup target %(target)s has schedules; delete them first") % {"target": target.name})
            return redirect("vmbackups:target", target.id)
        with audit(request, None, subject, "delete"):
            target.delete()
        return redirect("vmbackups:targets")
    if "remove_pool" in request.POST:
        row = get_object_or_404(target.pools.select_related("compute"), pk=request.POST["remove_pool"])
        if target.backups.exists():
            messages.error(request, _("Backup target %(target)s has backups; delete them first") % {"target": target.name})
        else:
            with audit(request, row.compute, subject, f"remove storage pool {row.pool}"):
                row.delete()
        return redirect("vmbackups:target", target.id)
    if form.is_valid():
        compute, name = form.cleaned_data["compute"], form.cleaned_data["pool"]
        try:
            with audit(request, compute, subject, f"add storage pool {name}"):
                pool = target_pool(connect(compute), name)
                # a target is one directory: the new pool must be the one the others are
                other = target.pools.select_related("compute").first()
                if other and not wvmConnect.same_directory(
                    target_pool(connect(other.compute), other.pool, other.pool_uuid), pool
                ):
                    raise OperationError(
                        gettext_noop(
                            "Storage pool %(pool)s of %(compute)s is not the same directory as "
                            "storage pool %(other)s of %(other_compute)s"
                        ),
                        pool=name,
                        compute=compute.name,
                        other=other.pool,
                        other_compute=other.compute.name,
                    )
                target.pools.create(compute=compute, pool=name, pool_uuid=pool.UUIDString())
        except libvirtError as err:
            form.add_error("pool", str(err))
        else:
            return redirect("vmbackups:target", target.id)
    return None


@superuser_only
def target(request, target_id):
    target = get_object_or_404(BackupTarget, pk=target_id)
    subject = f"Backup target {target.name}"
    form = TargetPoolForm(request.POST if "add_pool" in request.POST else None, target=target)
    first = target.pools.select_related("compute").first()
    if first and first.compute.cluster:
        host = first.compute
        ids = [h.pk for h in Compute.objects.prefetch_related("tags") if host.shares_cluster(h)]
        form.fields["compute"].queryset = form.fields["compute"].queryset.filter(pk__in=ids)
    if request.method == "POST" and {"delete", "remove_pool", "add_pool"} & set(request.POST):
        # a job into or out of the target holds it: its pools and the target do not change under it
        try:
            with claims.hold({claims.backup_target_key(target.pk): Claim.EXCLUSIVE}):
                if (done := _change_target(request, target, subject, form)) is not None:
                    return done
        except claims.Busy as busy:
            messages.error(request, busy_message(busy, request.user))
            return redirect("vmbackups:target", target.id)
    limit = TargetLimitForm(request.POST if "max_backups" in request.POST else None, instance=target)
    if limit.is_bound and limit.is_valid():
        with audit(request, None, subject, f"backups at once: {target.max_backups}, MiB/s at most: {target.max_speed or 'no limit'}"):
            target.save(update_fields=["max_backups", "max_speed"])
        said = (_("%(target)s takes %(count)s backups at once.") % {"target": target.name, "count": target.max_backups}
                if target.max_backups > 1 else _("%(target)s takes one backup at a time.") % {"target": target.name})
        if target.max_speed:
            said += " " + _("Backups of running VMs copy at %(speed)s MiB/s at most.") % {"speed": target.max_speed}
        messages.success(request, said)
        return redirect("vmbackups:target", target.id)
    if request.method == "POST" and "owners" in request.POST:
        target.owners = request.POST["owners"] == "1"
        with audit(request, None, subject, "open to VM owners" if target.owners else "closed to VM owners"):
            target.save(update_fields=["owners"])
        messages.success(request, _("VM owners with the backup permission may now use %(target)s.") % {"target": target.name}
                         if target.owners else _("Only superusers use %(target)s now.") % {"target": target.name})
        return redirect("vmbackups:target", target.id)
    if request.method == "POST" and "import" in request.POST:
        try:
            op = jobs.submit("backup.import", request.user, {"target": target.pk}, request.POST.get("submission_key", ""))
        except claims.Busy as busy:
            messages.error(request, busy_message(busy, request.user))
        except (jobs.SubmissionConflict, libvirtError) as err:
            messages.error(request, error_text(request, err))
        else:
            return redirect("operations:job", op.pk)
        return redirect("vmbackups:target", target.id)
    pools = [pool_state(row) for row in target.pools.select_related("compute").order_by("compute__name")]
    return render(request, "vmbackups/target.html", {"target": target, "pools": pools, "form": form, "limit": limit,
                                                     "worker_slots": concurrency(),
                                                     "managed": target.clusterstorage_set.exists(),
                                                     "backup_count": target.backups.count()})


@require_POST
@login_required
def create(request, instance_id):
    """Back up now, from the VM's Backups tab: a backup.create job."""
    instance = get_object_or_404(Instance, pk=instance_id)
    if not request.user.is_superuser:  # before the form is read: the job checks again
        get_instance(request.user, instance.pk, perm_type="backup")
    page = reverse("instances:instance", args=[instance.pk]) + "#backups"
    raw = {"instance": instance.pk, "target": request.POST.get("target", ""), "frozen": request.POST.get("frozen", "")}
    if raw["frozen"] == "auto":  # from the list of VMs: as the VM's own page has it ticked, when the guest agent answers
        try:
            raw["frozen"] = "1" if instance.proxy.get_status() == 1 and instance.proxy.is_agent_ready() else ""
        except libvirtError:
            raw["frozen"] = ""  # the job says what is wrong with the host
    asynchronous = request.headers.get("Accept") == "application/json"
    try:
        op = jobs.submit("backup.create", request.user, raw, request.POST.get("submission_key", ""))
    except claims.Busy as busy:
        problem = busy_message(busy, request.user)
    except (jobs.SubmissionConflict, libvirtError) as err:
        problem = error_text(request, err)
    except (ValueError, BackupTarget.DoesNotExist):
        problem = _("Choose a backup target")
    else:
        if asynchronous:
            from uuid import uuid4
            return JsonResponse({"job": str(op.pk), "url": reverse("operations:job", args=[op.pk]),
                                 "next_key": uuid4().hex}, status=202)
        jobs.remember_job(request, op)
        return redirect(page)
    if asynchronous:
        return JsonResponse({"error": str(problem)}, status=409)
    messages.error(request, problem)
    return redirect(page)


@superuser_only
def pools(request, compute_id):
    """The compute's active pools that keep disks as files (vrtManager file_pools: where a restore
    copies them), each with its type, for a form's pool suggestions (pool_choices.js); ?types=dir,netfs
    keeps those types only. Read as they are, not refreshed; none from a host not reached."""
    compute = get_object_or_404(Compute, pk=compute_id)
    types = request.GET.get("types", "").split(",")
    try:
        found = [{"name": name, "type": etree.fromstring(pool.XMLDesc(0)).get("type")}
                 for name, (pool, _path) in wvmConnect(compute.hostname, compute.login, compute.type).file_pools().items()]
    except libvirtError:
        found = []
    return JsonResponse([p for p in sorted(found, key=lambda p: p["name"]) if not types[0] or p["type"] in types], safe=False)


@dataclass
class CoverageRow:
    vm: Instance
    point: Backup | None
    checked: datetime.datetime | None
    count: int
    excluded: int
    upcoming: datetime.datetime | None
    overdue: bool
    job: object = None  # the backup of it that waits or runs
    targets: str = ""  # those it can be backed up to from the list, by id


def _back_up_from(coverage):
    """Gives each row its backup under way and the targets of its VM's host; the targets of any of them."""
    active = {op.resource: op for op in Operation.objects.filter(kind="backup.create", state__in=Operation.ACTIVE).order_by("-created_at")}
    by_host = targets_by_host({row.vm.compute for row in coverage if not row.vm.compute.read_only})
    offered = {target.pk: target for targets in by_host.values() for target in targets}
    for row in coverage:
        row.job = active.get(claims.instance_key(row.vm.uuid))
        if row.job:
            row.job.percent = percent_done(row.job.progress_done, row.job.progress_total)
        row.targets = " ".join(str(target.pk) for target in by_host.get(row.vm.compute_id, ()))
    return sorted(offered.values(), key=lambda target: target.name)


def protection(hosts=None, members=None, schedules=(), deleting=()):
    """Count usable chains and compare the latest point with daily schedule windows."""
    from .schedule import WINDOW, occurrences

    now = timezone.now()
    zone = timezone.get_default_timezone()
    today = timezone.localtime(now, zone).date()
    upcoming, due = {}, {}
    for policy, guest, *_details in schedules:
        if not policy.enabled:
            continue
        for day in (today, today + datetime.timedelta(days=1)):
            start = datetime.datetime.combine(day, policy.time, tzinfo=zone).astimezone(datetime.timezone.utc)
            if start > now:
                upcoming[guest.pk] = min(start, upcoming.get(guest.pk, start))
                break
        for _day, start in occurrences(policy, now):
            if start + WINDOW <= now:
                due[guest.pk] = max(start, due.get(guest.pk, start))

    vms = Instance.objects.filter(is_template=False).select_related("compute").order_by("name")
    if hosts is not None:
        vms = vms.filter(compute__in=hosts)
    if members is not None:
        vms = vms.filter(pk__in=members)
    backups = Backup.objects.filter(instance__in=vms, state=Backup.READY).annotate(
        base_uuid=F("manifest__parent")).only(
        "uuid", "instance_id", "parent_id", "created_at", "verified_at", "damage").order_by("-created_at", "-pk")
    by_id = {b.pk: b for b in backups if str(b.uuid) not in deleting}
    chains, latest = {}, {}
    counts, excluded = Counter(), Counter()
    for point in by_id.values():
        path = {}
        item = point
        usable, checked = False, None
        while item and item.pk not in chains and item.pk not in path and not item.damage:
            path[item.pk] = item
            if not item.parent_id:
                usable = not item.base_uuid
                break
            item = by_id.get(item.parent_id)
        if item and item.pk in chains:
            usable, checked = chains[item.pk]
        for part in reversed(path.values()):
            if part.parent_id:
                checked = min(checked, part.verified_at) if checked and part.verified_at else None
            else:
                checked = part.verified_at
            chains[part.pk] = usable, checked
        if usable:
            counts[point.instance_id] += 1
            latest.setdefault(point.instance_id, (point, checked))
        else:
            excluded[point.instance_id] += 1

    rows = []
    for vm in vms:
        point, checked = latest.get(vm.pk, (None, None))
        overdue = vm.pk in due and (not point or point.created_at < due[vm.pk])
        rows.append(CoverageRow(vm=vm, point=point, checked=checked, count=counts[vm.pk],
                         excluded=excluded[vm.pk], upcoming=upcoming.get(vm.pk), overdue=overdue))
    rows.sort(key=lambda row: (bool(row.point), not row.overdue, bool(row.checked)))
    return {"coverage": rows, "unscheduled": sum(not row.upcoming for row in rows),
            "unverified": sum(bool(row.point) and not row.checked for row in rows),
            "excluded_chains": sum(bool(row.excluded) for row in rows),
            "coverage_percent": round(100 * len(latest) / len(rows), 1) if rows else None,
            "covered": len(latest), "missing": len(rows) - len(latest),
            "verified": sum(bool(row.checked) for row in rows), "overdue": sum(row.overdue for row in rows)}


def backup_tabs():
    return [("protection", _("Latest backups")), ("runs", _("Scheduled backups")), ("all", _("All backups"))]


@superuser_only
def index(request):
    """The backups in three tabs: how well each VM is protected, how the schedules went, and every backup, newest first,
    filtered by VM name, target and state. Each reads only what it shows."""
    tab = request.GET.get("tab")
    if tab not in ("protection", "runs", "all"):  # a link with a filter is to the list
        tab = "all" if {"vm", "target", "state", "page"} & request.GET.keys() else "protection"
    rows = Backup.objects.select_related("target", "instance", "policy", "operation")
    navigation, hosts = {}, None
    clusters = Cluster.objects.order_by("customer", "datacenter", "name")
    selected = request.GET.get("scope", "")
    if selected:
        fleet = list(Compute.objects.prefetch_related("tags"))
        if selected.startswith("org:"):
            hosts = [h for h in fleet if h.customer == selected[4:]]
        else:
            cluster = get_object_or_404(clusters, pk=selected if selected.isdecimal() else 0)
            hosts = [h for h in fleet if cluster.contains(h)]
        rows = rows.filter(instance__compute__in=hosts)
        navigation["cluster_fields"] = {"scope": selected}
        navigation["physical_query"] = urlencode(navigation["cluster_fields"])
    elif "cluster" in request.GET:
        fleet = list(Compute.objects.all())
        navigation = fleet_tree.tree(request, fleet)
        if not navigation["active_cluster"]:
            from django.http import Http404
            raise Http404
        hosts = fleet_tree.scoped(request, fleet)
        rows = rows.filter(instance__compute__in=hosts)
        navigation["cluster_fields"] = {key: request.GET[key] for key in ("site", "customer", "cluster")}
    members = None
    targets = BackupTarget.objects.order_by("name")
    if group := navigation.get("scope_group"):
        members = Instance.objects.filter(compute__in=hosts, is_template=False)
        if navigation["logical_root"]:
            navigation["cluster_fields"]["logical"] = "1"
        else:
            navigation["cluster_fields"]["group"] = group
            members = fleet_tree.group_members(members, group)
        rows = rows.filter(instance__in=members)
        targets = targets.filter(pk__in=rows.values("target_id"))
    elif hosts is not None:
        targets = targets.filter(Q(pools__compute__in=hosts) | Q(pk__in=rows.values("target_id"))).distinct()
    vm, target, state = request.GET.get("vm", "").strip(), request.GET.get("target", ""), request.GET.get("state", "")
    if vm:
        rows = rows.filter(vm_name__icontains=vm)
    if target.isdigit():
        rows = rows.filter(target_id=int(target))
    if state in dict(Backup.STATES):
        rows = rows.filter(state=state)
    elif state == "damaged":  # ready, but a verification found damage
        rows = rows.filter(state=Backup.READY).exclude(damage=[])
    fields = navigation.get("cluster_fields", {})
    context = {
        "tab": tab, "tabs": backup_tabs(),
        "scopes": clusters, "selected_scope": selected, "scope_fields": urlencode(fields),
        "orgs": clusters.order_by("customer").values_list("customer", flat=True).distinct(), **navigation}
    deleting = pending_deletes()
    if tab == "all":
        # schedules add a backup of each VM a night: the list is read a page at a time, as the jobs are
        page = Paginator(rows, 50).get_page(request.GET.get("page"))
        return render(request, "vmbackups/index.html", {
            **context, "rows": page.object_list, "page": page, "targets": targets,
            "vm": vm, "target": target, "state": state, "pending_deletes": deleting,
            "page_query": urlencode({**fields, **{k: v for k, v in request.GET.items() if k != "page"}, "tab": "all"})})
    from django.db.models import OuterRef, Subquery

    recent = BackupRun.objects.filter(policy=OuterRef("policy"), instance=OuterRef("instance")).order_by("-day")
    runs = BackupRun.objects.filter(pk=Subquery(recent.values("pk")[:1])).select_related("operation")
    if hosts is not None:
        runs = runs.filter(instance__compute__in=hosts)
    if members is not None:
        runs = runs.filter(instance__in=members)
    latest = {(run.policy_id, run.instance_id): run for run in runs}
    schedules = []
    counts = Counter()
    for policy in BackupPolicy.objects.order_by("name"):
        guests = policy.vms()
        if hosts is not None:
            guests = guests.filter(compute__in=hosts)
        if members is not None:
            guests = guests.filter(pk__in=members)
        for guest in guests:
            run = latest.get((policy.pk, guest.pk))
            status = run.outcome if run else "waiting"
            if not policy.enabled:
                status = "disabled"
            counts[status] += 1
            label = BackupRun.OUTCOMES.get(status, _("Disabled") if not policy.enabled else _("Waiting"))
            schedules.append((policy, guest, run, label, status))
    if tab == "runs":
        grave = ["failed", "skipped", "running"]
        schedules.sort(key=lambda row: grave.index(row[-1]) if row[-1] in grave else len(grave))  # then by schedule and VM, as read
        return render(request, "vmbackups/index.html", {
            **context, "schedules": schedules, "outcomes": [(label, counts[key]) for key, label in BackupRun.OUTCOMES.items()]})
    covered = protection(hosts, members, schedules, deleting)
    return render(request, "vmbackups/index.html", {**context, "offered": _back_up_from(covered["coverage"]), **covered})


@require_POST
@login_required
def delete(request, uuid):
    """Delete a backup: a backup.delete job. The page it was asked from shows
    the backup as being deleted until it is gone."""
    backup = get_object_or_404(Backup, uuid=uuid)
    try:
        jobs.submit("backup.delete", request.user, {"backup": str(backup.uuid)}, request.POST.get("submission_key", ""))
    except claims.Busy as busy:
        messages.error(request, busy_message(busy, request.user))
    except (jobs.SubmissionConflict, libvirtError) as err:
        messages.error(request, error_text(request, err))
    else:
        messages.success(request, _("The backup of %(vm)s taken %(time)s is being deleted.") % {
            "vm": backup.vm_name, "time": timezone.localtime(backup.created_at).strftime("%Y-%m-%d %H:%M")})
    return redirect(same_origin_referer(request, reverse("vmbackups:index")))


@require_POST
@superuser_only
def verify(request, uuid):
    """Verify a backup: a backup.verify job, followed on its page."""
    backup = get_object_or_404(Backup, uuid=uuid)
    try:
        op = jobs.submit("backup.verify", request.user, {"backup": str(backup.uuid)}, request.POST.get("submission_key", ""))
    except claims.Busy as busy:
        messages.error(request, busy_message(busy, request.user))
    except (jobs.SubmissionConflict, libvirtError) as err:
        messages.error(request, error_text(request, err))
    else:
        return redirect("operations:job", op.pk)
    return redirect(same_origin_referer(request, reverse("vmbackups:index")))


@login_required
def restore(request, uuid):
    """Restore a ready backup as a new VM: a backup.restore job, followed on
    its page. A VM owner's goes to the VM's compute and its first disk's pool."""
    backup = get_object_or_404(Backup.objects.select_related("target", "instance__compute"), uuid=uuid,
                               state=Backup.READY)
    _may_restore(request.user, backup)
    place = None
    if not request.user.is_superuser:
        try:
            place = {"compute": backup.instance.compute, "pool": _vm_pool(backup.instance)}
        except (libvirtError, OperationError) as err:
            messages.error(request, error_text(request, err))
            return redirect(reverse("instances:instance", args=[backup.instance_id]) + "#backups")
    form = RestoreForm(request.POST or None, backup=backup, place=place)
    step = request.POST.get("step")
    valid = form.is_valid()
    if valid and step not in ("review", "edit"):
        data = {**form.cleaned_data, **(place or {})}
        raw = {"backup": str(backup.uuid), "compute": data["compute"].pk, "pool": data["pool"], "name": data["name"],
               "connect": data["connect"], "start": data["start"]}
        try:
            op = jobs.submit("backup.restore", request.user, raw, request.POST.get("submission_key", ""))
        except claims.Busy as busy:
            form.add_error(None, busy_message(busy, request.user))
        except (jobs.SubmissionConflict, libvirtError) as err:
            form.add_error(None, error_text(request, err))
        else:
            return redirect("operations:job", op.pk)
    return render(request, "vmbackups/restore.html", {
        "review": valid and step == "review", "backup": backup, "form": form, "place": place})


def _submit(request, kind, raw):
    """The job, or None with the reason shown."""
    try:
        return jobs.submit(kind, request.user, raw, request.POST.get("submission_key", ""))
    except claims.Busy as busy:
        messages.error(request, busy_message(busy, request.user))
    except (jobs.SubmissionConflict, libvirtError, OperationError) as err:
        messages.error(request, error_text(request, err))
    return None


@login_required
def restore_over(request, uuid):
    """Restore a ready backup over its own shut-off VM, after the page shows
    which volumes it makes: a backup.restore_over job, followed on its page."""
    backup = get_object_or_404(Backup.objects.select_related("target", "instance__compute"), uuid=uuid,
                               state=Backup.READY, instance__isnull=False)
    _may_restore(request.user, backup)
    if request.method == "POST" and (op := _submit(request, "backup.restore_over", {"backup": str(backup.uuid)})):
        return redirect("operations:job", op.pk)
    over, problem = None, None
    try:
        proxy = _proxy(unprotected(backup.instance))
        over = _over_plan(backup, proxy, owner=not request.user.is_superuser)
        names = _over_names(backup, proxy, over)
    except (OperationError, libvirtError) as err:
        over, problem = None, error_text(request, err)
    disks = [{"dev": dev, "old": over["old"][dev], "pool": pool, "name": names[dev]}
             for dev, pool in sorted(over["disks"].items())] if over else []
    return render(request, "vmbackups/restore_over.html", {"backup": backup, "disks": disks, "over": over,
                                                           "problem": problem})


@superuser_only
def restore_disk(request, uuid):
    """Restore one disk of a ready backup as a new volume: a backup.restore_disk job, followed on its page."""
    backup = get_object_or_404(Backup.objects.select_related("target"), uuid=uuid, state=Backup.READY)
    form = RestoreDiskForm(request.POST or None, backup=backup)
    step = request.POST.get("step")
    valid = form.is_valid()
    if valid and step not in ("review", "edit"):
        data = form.cleaned_data
        raw = {"backup": str(backup.uuid), "dev": data["dev"], "compute": data["compute"].pk, "pool": data["pool"],
               "name": data["name"]}
        if op := _submit(request, "backup.restore_disk", raw):
            return redirect("operations:job", op.pk)
    return render(request, "vmbackups/restore_disk.html", {
        "review": valid and step == "review", "backup": backup, "form": form})


def _place(request):
    """(the file system, or files.OWN for the guest's own layout; the path; the address of both without the path)"""
    system = request.GET.get("fs", files.OWN)[:200]
    if system and not re.fullmatch(r"(btrfsvol:)?/dev/[\w./@+:-]+", system):
        raise OperationError(gettext_noop("This is not a file system"))
    return system, files.clean(request.GET.get("path", "/")), urlencode({"fs": system}) if system else ""


@never_cache
@superuser_only
@require_GET
def browse(request, uuid):
    """The files in a ready backup."""
    backup = get_object_or_404(Backup.objects.select_related("target"), uuid=uuid, state=Backup.READY)
    context = {"backup": backup, "open": "path" in request.GET, "systems": None, "entries": [], "problem": "", "system": "", "path": "/", "base": ""}
    if context["open"]:
        reader = files.Reader(backup)
        try:
            system, path, context["base"] = _place(request)
            context.update(system=system, path=path)
            if request.GET.get("systems"):
                context["systems"] = reader.systems()
            else:
                context["entries"] = [{**vars(entry), "path": f"{path.rstrip('/')}/{entry.name}"} for entry in reader.folder(system, path)]
        except (OperationError, libvirtError) as err:
            context["problem"] = error_text(request, err)
            if not request.GET.get("fs") and context["path"] == "/" and not request.GET.get("systems"):
                with suppress(OperationError, libvirtError):  # no system of its own: its file systems, one by one
                    context["systems"] = reader.systems()
        names = context["path"].strip("/").split("/") if context["path"] != "/" else []
        context["crumbs"] = [(name, "/" + "/".join(names[:n + 1])) for n, name in enumerate(names)]
    return render(request, "vmbackups/files.html", context)


@never_cache
@superuser_only
@require_GET
def download_file(request, uuid):
    backup = get_object_or_404(Backup.objects.select_related("target"), uuid=uuid, state=Backup.READY)
    folder = "folder" in request.GET
    try:
        system, path, base = _place(request)
        with audit(request, None, f"Backup of {backup.vm_name}", f"download {path} of {timezone.localtime(backup.created_at):%Y-%m-%d %H:%M}"):
            parts = files.Reader(backup).stream(system, path, folder)
    except (OperationError, libvirtError) as err:
        messages.error(request, error_text(request, err))
        return redirect("vmbackups:browse", uuid)
    name = path.rsplit("/", 1)[-1] or backup.vm_name
    answer = StreamingHttpResponse(parts, content_type="application/gzip" if folder else "application/octet-stream")
    answer["Content-Disposition"] = content_disposition_header(True, name + (".tar.gz" if folder else ""))
    answer["X-Content-Type-Options"] = "nosniff"
    return answer


HISTORY_DAYS = 14  # the days a schedule's runs are shown for
# a day of a schedule on the list is marked as the first of these its runs came to
WORST_FIRST = (BackupRun.FAILED, BackupRun.SKIPPED, BackupRun.RUNNING, BackupRun.SUCCEEDED)
DAY_COUNTS = {BackupRun.SUCCEEDED: _("%(n)s backed up"), BackupRun.RUNNING: _("%(n)s running"),
              BackupRun.FAILED: _("%(n)s failed"), BackupRun.SKIPPED: _("%(n)s skipped")}


def history_days():
    """The local days of the run history, the oldest first."""
    today = timezone.localdate()
    return [today - datetime.timedelta(days=n) for n in range(HISTORY_DAYS - 1, -1, -1)]


@superuser_only
def policies(request):
    """The backup schedules, each with what its runs of each day came to."""
    days = history_days()
    counts = {}  # (schedule id, day) -> Counter of outcomes
    runs = (BackupRun.objects.filter(day__range=(days[0], days[-1])).order_by()
            .values_list("policy_id", "day", "state", "operation__state").annotate(n=Count("id")))
    for policy_id, day, state, job_state, n in runs:
        counts.setdefault((policy_id, day), Counter())[BackupRun.outcome_of(state, job_state)] += n
    rows = BackupPolicy.objects.select_related("target", "compute", "tag", "owner").annotate(vm_count=Count("instances"))
    rows = list(rows.order_by("name"))
    for policy in rows:
        policy.for_whom = told(policy, policy.vm_count)
        policy.now = policy.vms().count()
        policy.single = scope_of(policy) == "instances"
        policy.history = []
        for day in days:
            day_counts = counts.get((policy.pk, day), Counter())
            worst = next((outcome for outcome in WORST_FIRST if day_counts[outcome]), None)
            text = ", ".join(str(DAY_COUNTS[o] % {"n": day_counts[o]}) for o in WORST_FIRST if day_counts[o])
            policy.history.append({"day": day, "outcome": worst, "text": text})
    return render(request, "vmbackups/policies.html", {"policies": rows, "days": days})


@superuser_only
def policy_new(request):
    """A new backup schedule; owner is the superuser who saved it last."""
    chosen = [pk for pk in request.GET.getlist("vm") if pk.isdecimal() and len(pk) < 11]  # from the list of VMs
    form = PolicyForm(request.POST or None, initial={"scope": "instances", "instances": chosen} if chosen else None)
    if form.is_valid():
        with audit(request, None, f"Backup schedule {form.cleaned_data['name']}", "add"):
            policy = form.save(commit=False)
            policy.owner = request.user
            policy.save()
            form.save_m2m()
        messages.success(request, _("Backup schedule %(name)s is saved.") % {"name": policy.name})
        return redirect("vmbackups:policies")
    return render(request, "vmbackups/policy_new.html", {"form": form, "time_zone": settings.TIME_ZONE})


def test_now(request, policy):
    """A restore test of the VM of the schedule whose turn it is, asked for by hand."""
    from .extras import start_test

    back = redirect(reverse("vmbackups:policy", args=[policy.pk]) + "?tab=runs")
    try:
        row = start_test(policy, request.user)
    except claims.Busy as busy:
        messages.error(request, busy_message(busy, request.user))
    except libvirtError as err:
        messages.error(request, error_text(request, err))
    else:
        if row is None:
            messages.error(request, _("The schedule has no backup to test yet."))
        elif row.operation_id:
            messages.success(request, _("The restore of %(vm)s is being tested.") % {"vm": row.instance.name})
        else:
            messages.warning(request, words(row.note))
    return back


@superuser_only
def policy(request, policy_id):
    policy = get_object_or_404(BackupPolicy.objects.select_related("target", "compute", "owner"), pk=policy_id)
    subject = f"Backup schedule {policy.name}"
    if request.method == "POST" and "delete" in request.POST:
        with audit(request, None, subject, "delete"):  # its backups stay, without a schedule
            policy.delete()
        messages.success(request, _("Backup schedule %(name)s is deleted; its backups stay.") % {"name": policy.name})
        return redirect("vmbackups:policies")
    if request.method == "POST" and "test" in request.POST:
        return test_now(request, policy)
    form = PolicyForm(request.POST or None, instance=policy)
    if form.is_valid():
        with audit(request, None, subject, "change"):
            policy = form.save(commit=False)
            policy.owner = request.user
            policy.save()
            form.save_m2m()
        messages.success(request, _("Backup schedule %(name)s is saved.") % {"name": policy.name})
        return redirect("vmbackups:policies")
    days = history_days()
    runs = list(policy.runs.filter(day__range=(days[0], days[-1])).select_related("instance", "operation"))
    cells = {vm: {} for vm in policy.vms()}  # its VMs now, and those it ran for in these days
    for run in runs:
        cells.setdefault(run.instance, {})[run.day] = run
    grid = [(vm, [vm_runs.get(day) for day in days]) for vm, vm_runs in sorted(cells.items(), key=lambda i: i[0].name)]
    problems = sorted((run for run in runs if run.outcome in (BackupRun.FAILED, BackupRun.SKIPPED)),
                      key=lambda run: (run.day, run.instance.name), reverse=True)
    return render(request, "vmbackups/policy.html", {
        "tabs": (("settings", _("Settings")), ("runs", _("Runs"))), "tab": "runs" if request.GET.get("tab") == "runs" and request.method == "GET" else "settings",
        "tests": policy.tests.select_related("instance", "operation")[:20],
        "copies": policy.copies.filter(state=Backup.READY).count(), "policy": policy, "form": form, "days": days, "grid": grid,
                                                     "problems": problems, "time_zone": settings.TIME_ZONE})
