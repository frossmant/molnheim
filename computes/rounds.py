"""Maintenance of a cluster's hosts one after another: the VMs of a host move off, the host is patched outside the
panel, and its VMs come back before the next host's turn."""
from django.contrib import messages
from django.db import transaction
from django.db.models import F, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods, require_POST
from libvirt import libvirtError

from admin.decorators import superuser_only
from instances.models import LostStart
from logs.audit import audit
from molnheim.middleware import error_text, same_origin_referer
from operations import claims, jobs
from operations.models import Operation
from operations.utils import busy_message, words

from . import inventory as fleet_tree
from . import lost
from .jobs import brought_away, parallel_limit
from .models import Cluster, Compute, MaintenanceRound
from computes.views import read_hosts


def stage(compute, done):
    """Where the host is in the round: (its stage, the job that moves its VMs or None)."""
    job = Operation.objects.filter(kind__in=("host.bulk_migrate", "host.bring_back"), resource=claims.compute_key(compute.pk),
                                   state__in=Operation.ACTIVE).order_by("-created_at").first()
    if job is not None:
        return "returning" if job.kind == "host.bring_back" else "leaving", job
    if compute.maintenance:
        if compute.status is not True:
            return "away", None  # it restarts, or is off
        given = compute.shown_capacity
        return "unknown" if not given else "occupied" if given["active"] else "ready", None
    return "done" if compute.pk in done else "waiting", None


def _states(cluster):
    """{host: what the patch management knows of it, or None}"""
    from patches.models import PatchState

    hosts = [host for host in Compute.objects.order_by("name").prefetch_related("tags") if cluster.contains(host)]
    known = {state.compute_id: state for state in PatchState.objects.filter(compute__in=hosts)}
    return {host: known.get(host.pk) for host in hosts}


def _may_patch():
    from patches.models import PatchServer

    server = PatchServer.current()
    return bool(server and server.enabled and server.installs)


def _refusal(cluster):
    """Why the hosts cannot be patched by the panel, or None."""
    if not _may_patch():
        return _("Installing patches is turned off under Administration, Patch management")
    unknown = [host.name for host, state in _states(cluster).items() if state is None]
    if unknown:
        return _("The patch management does not know these hosts: %(names)s") % {"names": ", ".join(unknown)}
    return None


@superuser_only
@require_http_methods(["GET", "POST"])
def cluster_maintenance(request):
    hosts = list(Compute.objects.order_by("name").prefetch_related("tags"))
    navigation = fleet_tree.tree(request, hosts)
    cluster = get_object_or_404(Cluster, pk=navigation.get("active_cluster") or 0)
    here = reverse("cluster_maintenance") + "?" + navigation["physical_query"]
    if request.method == "POST":
        with audit(request, None, f"Cluster {cluster.name}", "maintenance round") as entry:
            if request.POST.get("action") == "start":
                automatic = request.POST.get("automatic") == "on"
                if automatic and (refused := _refusal(cluster)):
                    entry.skip = True
                    messages.error(request, refused)
                    return redirect(here)
                row, made = MaintenanceRound.objects.get_or_create(cluster=cluster, defaults={
                    "automatic": automatic, "which": "all" if request.POST.get("which") == "all" else "security", "owner": request.user, "tries": 1})
                entry.action, entry.skip = "start a round of patching its hosts" if automatic else "start a maintenance round", not made
            elif request.POST.get("action") == "go-on":
                went = MaintenanceRound.objects.filter(cluster=cluster).exclude(stopped=[]).update(
                    stopped=[], step={}, owner=request.user, tries=F("tries") + 1)
                entry.action, entry.skip = "go on with the round of patching its hosts", not went
            elif request.POST.get("action") == "by-hand":
                went = MaintenanceRound.objects.filter(cluster=cluster, automatic=True).update(automatic=False, stopped=[], step={})
                entry.action, entry.skip = "go on with the maintenance round by hand", not went
            elif request.POST.get("action") == "end":
                ended, _rows = MaintenanceRound.objects.filter(cluster=cluster).delete()
                entry.action, entry.skip = "end the maintenance round", not ended
            else:
                entry.skip = True
        return redirect(here)
    hosts = [host for host in hosts if cluster.contains(host)]
    read_hosts(hosts)
    current = MaintenanceRound.objects.filter(cluster=cluster).first()
    done = current.done if current else []
    for host in hosts:
        host.stage, host.job = stage(host, done)
        host.away = len(brought_away(host)) if host.maintenance else 0
    busy = any(host.stage not in ("done", "waiting") for host in hosts)
    states = {host.pk: state for host, state in _states(cluster).items()}
    for host in hosts:
        host.patches = states.get(host.pk)
    return render(request, "computes/round.html", {
        "may_patch": _may_patch(), "stopped": words(current.stopped) if current and current.stopped else "",
        **navigation, "cluster": cluster, "round": current, "hosts": hosts, "busy": busy,
        "finished": bool(hosts) and all(host.stage == "done" for host in hosts),
        "next_host": None if busy else next((host for host in hosts if host.stage == "waiting"), None)})


@require_POST
@superuser_only
def bring_back(request, compute_id):
    """Takes the host out of maintenance and queues the migrations of the VMs that maintenance moved away,
    both or neither."""
    compute = get_object_or_404(Compute, pk=compute_id)
    back = redirect(same_origin_referer(request, reverse("overview", args=[compute.pk])))
    if not compute.maintenance:
        messages.info(request, _("The status has already changed."))
        return back
    if compute.status is not True:
        messages.error(request, _("The host does not answer yet: its VMs come back once it does."))
        return back
    try:
        # a host that was lost still has the definitions of its VMs: they stand in the way of the VMs
        for row in LostStart.objects.filter(source=compute, cleared_at=None).select_related("target"):
            with audit(request, compute, f"VM {row.name}", "remove its old copy", instance=row.name, uuid=row.uuid):
                lost.clear_copy(compute, row)
        with transaction.atomic():
            Compute.objects.select_for_update().filter(pk=compute.pk).first()  # one maintenance change at a time
            moves = brought_away(compute)
            with audit(request, compute, f"Compute {compute.name}", "maintenance off"):
                Compute.objects.filter(pk=compute.pk).update(maintenance_since=None)
            op = None
            if moves:
                op = jobs.submit("host.bring_back", request.user, {"compute": compute.pk, "moves": moves,
                                 "parallel": min(2, parallel_limit())}, request.POST.get("submission_key", ""))
            for row in MaintenanceRound.objects.select_for_update().filter(~Q(cluster=None)):
                if row.cluster.contains(compute) and compute.pk not in row.done:
                    row.done = [*row.done, compute.pk]
                    row.save(update_fields=["done"])
    except claims.Busy as busy:
        messages.error(request, busy_message(busy, request.user))
    except (ValueError, jobs.SubmissionConflict, libvirtError) as err:
        messages.error(request, error_text(request, err))
    else:
        if op is not None:
            jobs.remember_job(request, op)
        messages.success(request, _("%(host)s is out of maintenance.") % {"host": compute.name})
    return back


def round_url(compute):
    """The round's page of the host's cluster."""
    return reverse("cluster_maintenance") + "?" + urlencode(
        {"site": compute.site_name, "customer": compute.customer, "cluster": compute.cluster})
