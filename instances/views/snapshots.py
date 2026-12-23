# Modified for Molnheim.
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST
from libvirt import libvirtError
from logs.audit import audit_vm
from operations import claims, jobs
from operations.utils import busy_message
from molnheim.middleware import error_text
from . import _back, get_instance, get_safe_redirect, serialize_instance_mutation


@require_POST
def snapshot(request, pk):
    return _snapshot_job(request, pk, "snapshot.create",
                         {"name": request.POST.get("name", ""), "description": request.POST.get("description", "")})


@require_POST
@serialize_instance_mutation
def delete_snapshot(request, pk):
    instance = get_instance(request.user, pk, perm_type="change")
    if not request.user.has_perm("instances.snapshot_instances"):
        raise PermissionDenied
    snap_name = request.POST.get("name", "")
    try:
        with audit_vm(request, instance, f"delete snapshot {snap_name}"):
            instance.proxy.snapshot_delete(snap_name)
    except libvirtError as err:
        messages.error(request, _("Snapshot was not deleted: %(err)s") % {"err": error_text(request, err)})
    return _back(request, pk, "snapshots")


@require_POST
def revert_snapshot(request, pk):
    return _snapshot_job(request, pk, "snapshot.revert", {"name": request.POST.get("name", "")})


@require_POST
def create_external_snapshot(request, pk):
    return _snapshot_job(request, pk, "snapshot.create",
                         {"name": request.POST.get("name", ""), "description": request.POST.get("description", ""),
                          "external": True, "memory": request.POST.get("memory") == "on",
                          "quiesce": request.POST.get("quiesce") == "on"})


@require_POST
def revert_external_snapshot(request, pk):
    return _snapshot_job(request, pk, "snapshot.revert", {"name": request.POST.get("name", ""), "external": True})


def _snapshot_job(request, pk, kind, params):
    """Queue a snapshot job on the VM: the job panel shows it; refusals become messages."""
    get_instance(request.user, pk, perm_type="change")
    if not request.user.has_perm("instances.snapshot_instances"):
        raise PermissionDenied
    try:
        op = jobs.submit(kind, request.user, {"instance": pk, **params}, request.POST.get("submission_key", ""))
    except claims.Busy as busy:
        messages.error(request, busy_message(busy, request.user))
    except jobs.SubmissionConflict as err:
        messages.error(request, str(err))
    except libvirtError as err:
        messages.error(request, error_text(request, err))
    else:
        jobs.remember_job(request, op)
    if request.POST.get("inventory"):
        return get_safe_redirect(request)
    return _back(request, pk, "snapshots")


@require_POST
def delete_external_snapshot(request, pk):
    return _snapshot_job(request, pk, "snapshot.delete", {"name": request.POST.get("name", "")})
