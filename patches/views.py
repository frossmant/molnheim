from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from admin.decorators import needs, superuser_only
from instances.models import Instance
from logs.audit import audit

from . import reader
from .client import PatchError
from .forms import ServerForm
from .models import Advisory, PatchServer, PatchState


@never_cache
@superuser_only
@require_GET
def index(request):
    """Health, Patches: every VM and host the server has, those that miss security patches first."""
    states = list(PatchState.objects.select_related("instance__compute", "compute").defer("patches").order_by("-security", "-reboot", "-other", "name"))
    known = [state for state in states if state.instance_id or state.compute_id]
    return render(request, "patches/index.html", {
        "tab": "patches", "server": PatchServer.current(), "states": known, "strangers": [state for state in states if state.host is None],
        "missing": Instance.objects.filter(is_template=False, patch_state=None).select_related("compute").order_by("name"),
        "totals": {"security": sum(state.security > 0 for state in known), "reboot": sum(state.reboot for state in known),
                   "clean": sum(not state.total and state.read_at is not None for state in known)}})


@never_cache
@superuser_only
@require_GET
def detail(request, pk):
    state = get_object_or_404(PatchState.objects.select_related("instance__compute", "compute"), pk=pk)
    cves = dict(Advisory.objects.filter(name__in=state.security_names).values_list("name", "cves"))
    return render(request, "patches/detail.html", {
        "tab": "patches", "state": state, "server": PatchServer.current(),
        "patches": [{**patch, "cves": cves.get(patch["name"], [])} for patch in state.patches]})


@superuser_only
@require_POST
def acknowledge(request, pk):
    """Until another security patch is missing."""
    state = get_object_or_404(PatchState.objects.select_related("instance", "compute"), pk=pk)
    with audit(request, state.host, f"Patches of {state.name}", "acknowledge missing patches"):
        PatchState.objects.filter(pk=pk).update(accepted=state.sign)
    return redirect("attention")


@never_cache
@needs("manage_settings")
@require_http_methods(["GET", "POST"])
def settings(request):
    server = PatchServer.current()
    form = ServerForm(request.POST or None, instance=server)
    if request.method == "POST" and form.is_valid():
        with audit(request, None, "Patch management", "change" if server else "add"):
            saved = form.save(commit=False)
            saved.asked, saved.error = True, ""
            saved.save()
        if "test" not in request.POST:
            messages.success(request, _("Saved."))
            return redirect("patches:settings")
        try:
            count = reader.test(saved)
        except PatchError as error:
            messages.error(request, _("Saved, but the server cannot be read: %(error)s") % {"error": error})
        else:
            messages.success(request, _("Saved. The server answered: the user sees %(count)s systems there.") % {"count": count})
        return redirect("patches:settings")
    return render(request, "patches/settings.html", {
        "form": form, "server": server, "known": PatchState.objects.exclude(instance=None, compute=None).count(), "systems": PatchState.objects.count()})


@superuser_only
@require_POST
def read_now(request):
    if PatchServer.objects.filter(enabled=True).update(asked=True):
        messages.success(request, _("The patches are read within a minute or two."))
    return redirect("patches:index")


@needs("manage_settings")
@require_POST
def remove(request):
    with audit(request, None, "Patch management", "delete"):
        PatchServer.objects.all().delete()
        PatchState.objects.all().delete()
        Advisory.objects.all().delete()
    messages.success(request, _("The server and what was read from it are removed from the panel."))
    return redirect("patches:settings")
