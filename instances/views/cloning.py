# Modified for Molnheim.
from django.contrib import messages
from django.contrib.auth.decorators import permission_required
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_POST
from libvirt import libvirtError
from operations import claims, jobs
from molnheim.middleware import error_text
from . import _busy, get_instance, serialize_user_quota


def _clone_source(user, pk):
    """Cloning copies the source disks, so it needs change permission on the
    source VM. Templates are meant to be deployed from, so viewing is enough."""
    instance = get_instance(user, pk)
    if not instance.is_template:
        instance = get_instance(user, pk, perm_type="change")
    return instance


@require_POST
@permission_required("instances.clone_instances", raise_exception=True)
@serialize_user_quota
def clone(request, pk):
    _clone_source(request.user, pk)  # 403/404 first
    try:
        op = jobs.submit("instance.clone", request.user, {"instance": pk, **request.POST.dict()},
                         request.POST.get("submission_key", ""))
    except claims.Busy as busy:
        return _busy(request, pk, busy)
    except (jobs.SubmissionConflict, libvirtError, ValueError) as err:
        messages.error(request, error_text(request, err))
    else:
        jobs.remember_job(request, op)
    return redirect(reverse("instances:instance", args=[pk]))
