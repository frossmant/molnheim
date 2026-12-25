from django.contrib import messages
from django.db import transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from admin.decorators import superuser_only
from instances.models import Instance
from logs.audit import audit

from . import watch
from .forms import UpsForm
from .models import HostPower, StartOrder, Ups


@never_cache
@superuser_only
@require_GET
def index(request):
    rows = StartOrder.objects.select_related("instance__compute").order_by("instance__compute__name", "place", "instance__name")
    states = {state.compute_id: state for state in HostPower.objects.all()}
    hosts = {}
    for row in rows:
        host = row.instance.compute
        state = states.get(host.pk)
        row.autostart = state is not None and row.instance.uuid in state.autostart
        hosts.setdefault(host.pk, (host, []))[1].append(row)
    acting = list(HostPower.objects.exclude(phase="").select_related("compute").order_by("compute__name"))
    for state in acting:
        state.mains = watch.mains(state.compute)
    return render(request, "power/index.html", {
        "upses": Ups.objects.prefetch_related("hosts"), "hosts": list(hosts.values()),
        "acting": acting,
        "others": Instance.objects.filter(is_template=False, start_order=None).select_related("compute").order_by("name")})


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
        last = {}
        for vm in added:  # after those its host has
            if vm.compute_id not in last:
                last[vm.compute_id] = max(StartOrder.objects.filter(instance__compute=vm.compute_id).values_list("place", flat=True), default=0)
            last[vm.compute_id] = min(999, last[vm.compute_id] + 1)
            StartOrder.objects.create(instance=vm, place=last[vm.compute_id])
    messages.success(request, _("Saved."))
    return redirect("power:index")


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
