"""Restarts a VM so that it uses its saved settings, now or at a time (the job instance.restart)."""
from datetime import datetime
from datetime import timezone as tz

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST
from libvirt import libvirtError

from instances.models import PowerSchedule
from logs.audit import audit_vm
from molnheim.middleware import error_text
from operations import claims, jobs
from operations.utils import busy_message

from . import _back, _power_instance


def due_time(text):
    """The time of a form's hidden UTC field (static/js/local_time.js), or None if it is none to come."""
    try:
        due = datetime.strptime(text, "%Y-%m-%dT%H:%M").replace(tzinfo=tz.utc)
    except ValueError:
        return None
    return due if due > timezone.now() else None


@require_POST
def restart_vm(request, pk):
    vm = _power_instance(request.user, pk)
    if vm.is_template:
        raise PermissionDenied
    if request.POST.get("when") == "later":
        if not request.user.is_superuser:  # as the other scheduled power actions
            raise PermissionDenied
        due = due_time(request.POST.get("due", ""))
        if due is None:
            messages.error(request, _("Choose a time to come."))
        else:
            with audit_vm(request, vm, f"schedule restart {due:%Y-%m-%d %H:%M} UTC"):
                PowerSchedule.objects.filter(instance=vm, action="restart", daily=False).delete()
                PowerSchedule.objects.create(instance=vm, owner=request.user, uuid=vm.uuid, due=due, action="restart")
            messages.success(request, _("The restart is scheduled."))
        return _back(request, pk, "vm-notifications")
    if request.POST.get("when") == "cancel":
        if not request.user.is_superuser:
            raise PermissionDenied
        with audit_vm(request, vm, "cancel scheduled restart"):
            PowerSchedule.objects.filter(instance=vm, action="restart", daily=False).delete()
        return _back(request, pk, "vm-notifications")
    try:
        op = jobs.submit("instance.restart", request.user, {"instance": pk}, request.POST.get("submission_key", ""))
    except claims.Busy as busy:
        messages.error(request, busy_message(busy, request.user))
    except jobs.SubmissionConflict as err:
        messages.error(request, str(err))
    except libvirtError as err:
        messages.error(request, error_text(request, err))
    else:
        jobs.remember_job(request, op)
    return _back(request, pk, "vm-notifications")
