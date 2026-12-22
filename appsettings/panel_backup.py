import os

from django import forms
from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods

from admin.decorators import superuser_only
from admin.installation import installation
from logs.audit import audit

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
        with audit(request, None, "Molnheim", "Request panel backup"):
            PanelBackup.objects.filter(pk=1).exclude(status="running").update(requested=True)
        return redirect("vmbackups:panel")
    form = ScheduleForm(request.POST if request.method == "POST" else None, instance=schedule)
    if available and form.is_valid():
        with audit(request, None, "Molnheim", f"Daily backup {schedule.enabled} {schedule.daily}"):
            schedule.save(update_fields=["enabled", "daily"])
        messages.success(request, _("Saved: %(settings)s") % {"settings": _("Schedule")})
        return redirect("vmbackups:panel")
    return render(request, "panel_backup.html", {
        "form": form, "schedule": schedule, "available": available, "zone": settings.TIME_ZONE,
        "latest": installation(settings.BASE_DIR).get("backup"),
        "keep": os.environ.get("MOLNHEIM_DAILY_BACKUP_KEEP", "7"),
    })
