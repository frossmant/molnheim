from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_noop
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from libvirt import libvirtError

from admin.decorators import needs, superuser_only
from instances.models import Instance
from logs.audit import audit
from operations import jobs
from operations.claims import Busy
from operations.utils import busy_message
from vrtManager.util import OperationError

from . import install, reader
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


def _before(request, state, key):
    """The job that takes a snapshot of the VM first, or None for a host."""
    if state.instance is None:
        return None
    return jobs.submit("snapshot.create", request.user, {
        "instance": state.instance_id, "name": f"before-patches-{timezone.localtime():%Y%m%d-%H%M}",
        "description": gettext_noop("Taken before patches were installed"), "external": True}, f"{key}-s")


@superuser_only
@require_POST
def install_patches(request):
    """Queues a job for each chosen system; those that cannot be patched now are told."""
    base, ids = request.POST.get("submission_key", ""), [pk for pk in request.POST.getlist("state") if pk.isdecimal() and len(pk) <= 18]
    if len(base) < 8 or len(base) > 40:
        return HttpResponse(status=400)
    queued = []
    states = PatchState.objects.select_related("instance__compute", "compute").exclude(instance=None, compute=None).filter(pk__in=ids[:500]).order_by("name")
    for state in states:
        name, key = (state.instance or state.compute).name, f"{base}-{state.pk}"
        params = {"state": state.pk, "which": request.POST.get("which", ""), "names": request.POST.getlist("patch"), "restart": "restart" in request.POST}
        try:
            install.InstallPatches().plan(request.user, jobs.get_kind("patches.install").normalize(params))  # refused before its snapshot is taken
            before = _before(request, state, key) if "snapshot" in request.POST else None
            queued.append(jobs.submit("patches.install", request.user, {**params, "snapshot": before.pk if before else ""}, key))
        except Busy as busy:
            messages.error(request, f"{name}: {busy_message(busy, request.user)}")
        except (OperationError, libvirtError, jobs.SubmissionConflict) as error:
            messages.error(request, f"{name}: {error}")
    if len(queued) == 1:
        return redirect("operations:job", queued[0].pk)
    if queued:
        messages.success(request, _("%(count)s installations are queued. Two run at a time; the Jobs page follows them.") % {"count": len(queued)})
    elif not ids:
        messages.info(request, _("Choose at least one VM or host."))
    return redirect("patches:index")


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
