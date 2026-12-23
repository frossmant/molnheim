from django.http import Http404
from django.shortcuts import render
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET
from libvirt import libvirtError

from admin.decorators import superuser_only
from computes.models import Compute
from instances.jobs import migration_target
from molnheim.middleware import error_text

from . import get_instance
from .migration import migration_refusal


@superuser_only
@require_GET
@never_cache
def quick_action(request, pk, action):
    """Load live checks only for the selected VM. Existing job endpoints handle submission."""
    if action not in ("snapshots", "migrate"):
        raise Http404
    vm = get_instance(request.user, pk, perm_type="change")
    context = {"instance": vm, "action": action}
    try:
        if vm.held_by_job:
            context["error"] = _("Wait for the current VM job to finish.")
        elif action == "snapshots":
            if vm.snapshot_warning:
                context["error"] = vm.snapshot_warning
            elif vm.snapshot_jobs or vm.internal_snapshots or vm.newer_than_current_snapshot:
                context["error"] = _("External snapshot unavailable. Check disk jobs and snapshot history.")
            else:
                context["freeze"] = vm.status == 1 and vm.guest_agent_ready
        else:
            hosts = list(Compute.objects.exclude(pk=vm.compute_id).order_by("name"))
            context["error"] = migration_refusal(vm, len(hosts) + 1, vm.proxy.get_hostdevs())
            if not context["error"]:
                targets = []
                for host in hosts:
                    try:
                        migration_target(vm, host.pk)
                    except libvirtError:
                        continue
                    targets.append((host, vm.compute.shares_cluster(host)))
                context["targets"] = targets
                if not targets:
                    context["error"] = _("No host can take this VM right now.")
    except libvirtError as exc:
        context["error"] = error_text(request, exc)
    return render(request, "instances/quick_action.html", context)
