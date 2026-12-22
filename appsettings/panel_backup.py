import os

from django import forms
from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods

from admin.decorators import superuser_only
from admin.installation import installation
from django.db import transaction
from logs.audit import audit, request_ip
from operations import jobs
from operations.models import Operation

from .models import PanelBackup


class ScheduleForm(forms.ModelForm):
    class Meta:
        model = PanelBackup
        fields = ["enabled", "daily"]
        labels = {"enabled": _("Enabled"), "daily": _("Daily at")}
        widgets = {"daily": forms.TimeInput(format="%H:%M", attrs={"type": "time"})}


@superuser_only
@require_http_methods(["GET", "POST"])
def panel_backup(request):
    schedule, _created = PanelBackup.objects.get_or_create(pk=1)
    available = schedule.scheduling_allowed()
    if request.method == "POST" and "run" in request.POST:
        with transaction.atomic():
            row = PanelBackup.objects.select_for_update().get(pk=1)
            if row.status == "running" or (row.requested and Operation.objects.filter(
                    pk=row.job_id, state=Operation.RUNNING).exists()):
                messages.info(request, _("Backup already requested or running."))
            else:
                op = jobs.start_system("Molnheim", kind="panel.backup", actor=request.user,
                                       ip=request_ip(request), phase="Waiting for backup timer")
                row.requested, row.job_id = True, op.pk
                row.save(update_fields=["requested", "job_id"])
        return redirect("vmbackups:panel")
    form = ScheduleForm(request.POST if request.method == "POST" else None, instance=schedule)
    if available and form.is_valid():
        with audit(request, None, "Molnheim", f"Daily backup {schedule.enabled} {schedule.daily}"):
            schedule.save(update_fields=["enabled", "daily"])
        messages.success(request, _("Saved: %(settings)s") % {"settings": _("Schedule")})
        return redirect("vmbackups:panel")
    return render(request, "panel_backup.html", {
        "backup_job": Operation.objects.filter(pk=schedule.job_id, kind="panel.backup").first(),
        "form": form, "schedule": schedule, "available": available, "zone": settings.TIME_ZONE,
        "latest": installation(settings.BASE_DIR).get("backup"),
        "keep": os.environ.get("MOLNHEIM_DAILY_BACKUP_KEEP", "7"),
    })
