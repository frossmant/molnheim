# Modified for Molnheim.
from accounts.rights import vm_rights
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_POST
from libvirt import libvirtError
from operations import claims, jobs
from molnheim.middleware import error_text
from instances.setup import tag_names
from ..utils import in_mib
from . import _busy, get_instance, serialize_user_quota


def _clone_source(user, pk):
    """Cloning copies the source disks, so it needs change permission on the
    source VM. Templates are meant to be deployed from, so viewing is enough
    (vm_rights)."""
    instance = get_instance(user, pk)
    if "clone" not in vm_rights(user, instance) or (instance.compute.read_only and not instance.is_template):
        raise PermissionDenied
    return instance


@require_POST
@serialize_user_quota
def clone(request, pk):
    _clone_source(request.user, pk)  # 403/404 first
    try:
        op = jobs.submit("instance.clone", request.user, {"instance": pk, **request.POST.dict(), "vm_tags": ",".join(tag_names(request.POST.getlist("vm-tags"))), **({"clone-memory": in_mib(request.POST, "clone-memory")} if "clone-memory" in request.POST else {})},
                         request.POST.get("submission_key", ""))
    except claims.Busy as busy:
        return _busy(request, pk, busy)
    except (jobs.SubmissionConflict, libvirtError, ValueError) as err:
        messages.error(request, error_text(request, err))
    else:
        jobs.remember_job(request, op)
    return redirect(reverse("instances:instance", args=[pk]))
