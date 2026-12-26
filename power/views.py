from django.contrib import messages
from django.db import transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from admin.decorators import superuser_only
from computes.models import Cluster, Compute
from instances.models import Instance
from logs.audit import audit

from . import watch
from .forms import UpsForm
from .models import HostPower, StartOrder, Ups


def address(cluster):
    """Where the start order of the cluster's hosts is."""
    return reverse("availability") + "?" + urlencode({"site": cluster.datacenter, "customer": cluster.customer, "cluster": cluster.name})


def append(vms):
    """Gives VMs without a number the next ones of their host."""
    last = {}
    for vm in vms:
        if vm.compute_id not in last:
            last[vm.compute_id] = max(StartOrder.objects.filter(instance__compute=vm.compute_id).values_list("place", flat=True), default=0)
        last[vm.compute_id] = min(999, last[vm.compute_id] + 1)
        StartOrder.objects.create(instance=vm, place=last[vm.compute_id])


def order_of(hosts):
    """The start order of these hosts, for the page of their cluster (computes.availability): {order: [(host, its rows)], addable: the VMs without a number}."""
    states, found = {state.compute_id: state for state in HostPower.objects.filter(compute__in=hosts)}, {}
    for row in StartOrder.objects.filter(instance__compute__in=hosts).select_related("instance__compute").order_by("instance__compute__name", "place", "instance__name"):
        host = row.instance.compute
        row.autostart = host.pk in states and row.instance.uuid in states[host.pk].autostart
        rows = found.setdefault(host.pk, (host, []))[1]
        row.together = bool(rows) and rows[-1].place == row.place
        rows.append(row)
    return {"order": list(found.values()), "order_short": sum(len(rows) for _host, rows in found.values()) <= 12, "addable": Instance.objects.filter(is_template=False, start_order=None, compute__in=hosts).select_related("compute").order_by("name")}


@never_cache
@superuser_only
@require_GET
def index(request):
    hosts = list(Compute.objects.prefetch_related("tags"))
    clusters = [(cluster, address(cluster) + "#order", StartOrder.objects.filter(instance__compute__in=[host.pk for host in hosts if cluster.contains(host)]).count())
                for cluster in Cluster.objects.order_by("customer", "datacenter", "name") if any(cluster.contains(host) for host in hosts)]
    acting = list(HostPower.objects.exclude(phase="").select_related("compute").order_by("compute__name"))
    for state in acting:
        state.mains = watch.mains(state.compute)
    return render(request, "power/index.html", {
        "upses": Ups.objects.prefetch_related("hosts"), "clusters": clusters, "acting": acting})


@never_cache
@superuser_only
@require_http_methods(["GET", "POST"])
def edit(request, pk=None):
    ups = get_object_or_404(Ups, pk=pk) if pk else None
    form = UpsForm(request.POST or None, instance=ups)
    if request.method == "POST" and form.is_valid():
        with audit(request, None, f"UPS {form.cleaned_data['name']}", "change" if pk else "add"):
            saved = form.save()
        if saved.enabled:
            watch.read(saved)
            if saved.error:
                messages.warning(request, _("Saved, but the UPS cannot be read."))
                return redirect("power:index")
        messages.success(request, _("Saved."))
        return redirect("power:index")
    return render(request, "power/ups.html", {"form": form, "ups": ups})


@superuser_only
@require_POST
def delete(request, pk):
    ups = get_object_or_404(Ups, pk=pk)
    with audit(request, None, f"UPS {ups.name}", "delete"):
        ups.delete()
    return redirect("power:index")


@superuser_only
@require_POST
def save_order(request):
    """The numbers as shown, and the VMs added: a removed one is ticked."""
    rows = list(StartOrder.objects.select_related("instance__compute"))
    changed = []
    for row in rows:
        try:
            place, wait = int(request.POST.get(f"place-{row.pk}", row.place)), int(request.POST.get(f"wait-{row.pk}", row.wait))
        except ValueError:
            return HttpResponseBadRequest()
        if not (1 <= place <= 999 and 0 <= wait <= 3600):
            return HttpResponseBadRequest()
        # a switch that is off is not sent: known by the number beside it
        agent = f"agent-{row.pk}" in request.POST if f"wait-{row.pk}" in request.POST else row.agent
        if (place, wait, agent) != (row.place, row.wait, row.agent):
            row.place, row.wait, row.agent = place, wait, agent
            changed.append(row)
    gone = [row for row in rows if f"remove-{row.pk}" in request.POST]
    added = Instance.objects.filter(pk__in=[pk for pk in request.POST.getlist("vm") if pk.isdecimal()], is_template=False, start_order=None).select_related("compute")
    names = [*(f"{row.instance.name} {row.place}" for row in changed if row not in gone), *(f"+{vm.name}" for vm in added), *(f"-{row.instance.name}" for row in gone)]
    with audit(request, None, "Start order", "change " + ", ".join(names)[:800]), transaction.atomic():
        StartOrder.objects.bulk_update(changed, ["place", "wait", "agent"])
        StartOrder.objects.filter(pk__in=[row.pk for row in gone]).delete()
        append(added)
    messages.success(request, _("Saved."))
    key = request.POST.get("cluster", "")
    cluster = Cluster.objects.filter(pk=key).first() if key.isdecimal() and len(key) <= 18 else None
    return redirect(address(cluster) + "#order") if cluster else redirect("power:index")


@superuser_only
@require_POST
def act(request, pk):
    """Starts the VMs of a host now, or leaves them off."""
    state = get_object_or_404(HostPower.objects.select_related("compute"), pk=pk)
    action = request.POST.get("action")
    if action not in ("start", "forget"):
        return HttpResponseBadRequest()
    with audit(request, state.compute, f"Compute {state.compute.name}", "power cut: start its VMs now" if action == "start" else "power cut: leave its VMs off"):
        if action == "start":
            HostPower.objects.filter(pk=pk, phase=HostPower.WAITING).update(phase=HostPower.STARTING, since=timezone.now(), off=False)
        else:
            HostPower.objects.filter(pk=pk).update(phase="", vms=[], problems=[], uptime=None)
    return redirect("power:index")
