import fcntl
from datetime import timedelta
import os
import re
import shutil

from django.core.exceptions import PermissionDenied
from django.core.management.base import CommandError
from django.http import Http404

from . import archive_test

from django import forms
from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import gettext_noop
from django.views.decorators.http import require_http_methods

from admin.decorators import needs
from admin.installation import installation
from django.db import transaction
from logs.audit import audit, request_ip
from operations import jobs
from operations.models import Operation
from computes.models import Compute
from operations.utils import say, words
from vmbackups.models import BackupTarget

from .models import PanelBackup


LATE = timedelta(days=2)


def archives():
    root = settings.BASE_DIR / "backups"
    return sorted((path.name for path in root.glob("molnheim-backup-*")
                   if re.fullmatch(r"molnheim-backup-[0-9]{8}-[0-9]{6}", path.name)
                   and not path.is_symlink() and path.is_dir()), reverse=True)


def manage_archive(request):
    name = request.POST["archive"]
    action = request.POST.get("action")
    root = settings.BASE_DIR / "backups"
    if action not in ("verify", "delete") or name not in archives():
        raise Http404
    try:
        # Share the CLI lock with creation and retention.
        with open(root / ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if name not in archives():
                raise Http404
            with audit(request, None, name, f"{action} backup"):
                if action == "verify":
                    found = archive_test.trial(root / name)
                    if name == archives()[0]:
                        archive_test.keep(found)
                    if found["wrong"]:
                        raise CommandError(words(found["wrong"]))
                    messages.success(request, _("It would do: %(name)s") % {"name": name})
                else:
                    shutil.rmtree(root / name)
                    messages.success(request, _("Backup removed · %s") % name)
    except BlockingIOError:
        messages.error(request, _("Another backup operation is running."))
    except CommandError as exc:
        messages.error(request, f"{name} · {exc}")
    except OSError:
        messages.error(request, _("Could not access backup · %s") % name)
    return redirect("vmbackups:panel")


def trouble():
    """For the Health page and a cluster's readiness: why the panel could not be put back from its newest backup, as messages, or []."""
    schedule = PanelBackup.objects.filter(pk=1).first()
    if schedule and schedule.tested.get("wrong"):
        return schedule.tested["wrong"]
    if not PanelBackup.scheduling_allowed() or schedule and not schedule.enabled:
        return []  # it is backed up in another way, or not on purpose
    if schedule and schedule.copy.get("error") and timezone.now().timestamp() - schedule.copy.get("at", schedule.copy.get("since", 0)) > LATE.total_seconds():
        return say(gettext_noop("The panel's backup was not copied to its second place for two days:")) + schedule.copy["error"]
    newest = installation(settings.BASE_DIR).get("backup")
    if newest and timezone.now() - newest > LATE:
        return say(gettext_noop("The panel's newest backup is more than two days old."))
    if not newest and Compute.objects.filter(instance__created__lt=timezone.now() - LATE).exists():
        return say(gettext_noop("The panel was never backed up."))
    return []


def second_place():
    """Whether the newest backups are copied elsewhere too."""
    schedule = PanelBackup.objects.filter(pk=1).first()
    return bool(schedule and schedule.copy.get("target"))


class CopyForm(forms.Form):
    target = forms.ModelChoiceField(BackupTarget.objects.order_by("name"), label=_("Backup target"), required=False, empty_label=_("None"),
                                    help_text=_("Choose one on another machine than the panel."))
    password = forms.CharField(label=_("Password"), required=False, min_length=12, max_length=200, strip=False, widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}),
                               help_text=_("Write it down outside the panel: without it nobody can open the copies. Empty keeps the one that is set."))

    def __init__(self, *args, schedule, **kwargs):
        super().__init__(*args, initial={"target": schedule.copy.get("target")}, **kwargs)
        self.schedule = schedule

    def clean(self):
        data = super().clean()
        if data.get("target") and not data.get("password") and not self.schedule.copy_password and "password" not in self.errors:
            self.add_error("password", _("Choose a password: the backup holds the keys to all hosts."))
        return data

    def save(self):
        row, target = self.schedule, self.cleaned_data["target"]
        if password := self.cleaned_data["password"]:
            row.copy_password = password
        if not target:
            row.copy, row.copy_password = {}, ""
        elif password or target.pk != row.copy.get("target"):  # the newest goes there anew
            row.copy = {"target": target.pk, "since": timezone.now().timestamp()}
        row.save(update_fields=["copy", "copy_password"])


class ScheduleForm(forms.ModelForm):
    class Meta:
        model = PanelBackup
        fields = ["enabled", "daily"]
        labels = {"enabled": _("Enabled"), "daily": _("Daily at")}
        widgets = {"daily": forms.TimeInput(format="%H:%M", attrs={"type": "time"})}


@needs("manage_panel_backup")
@require_http_methods(["GET", "POST"])
def panel_backup(request):
    if request.method == "POST" and "archive" in request.POST:
        return manage_archive(request)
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
    copying = CopyForm(request.POST if "copy" in request.POST else None, schedule=schedule, prefix="copy")
    if "copy" in request.POST:
        if not request.user.is_superuser:  # it goes to a host, with the keys to all of them
            raise PermissionDenied
        if copying.is_valid():
            with audit(request, None, "Molnheim", f"second place of the backups: {copying.cleaned_data['target'] or 'none'}"):
                copying.save()
            messages.success(request, _("Saved: %(settings)s") % {"settings": _("Second place")})
            return redirect("vmbackups:panel")
    form = ScheduleForm(request.POST if request.method == "POST" and "copy" not in request.POST else None, instance=schedule)
    if available and form.is_valid():
        with audit(request, None, "Molnheim", f"Daily backup {schedule.enabled} {schedule.daily}"):
            schedule.save(update_fields=["enabled", "daily"])
        messages.success(request, _("Saved: %(settings)s") % {"settings": _("Schedule")})
        return redirect("vmbackups:panel")
    return render(request, "panel_backup.html", {
        "backup_job": Operation.objects.filter(pk=schedule.job_id, kind="panel.backup").first(),
        "form": form, "schedule": schedule, "available": available, "zone": settings.TIME_ZONE,
        "copying": copying if request.user.is_superuser else None, "copied": schedule.copy, "copied_at": timezone.datetime.fromtimestamp(schedule.copy["at"], timezone.get_current_timezone()) if schedule.copy.get("at") else None,
        "opened_at": timezone.datetime.fromtimestamp(schedule.copy["opened"], timezone.get_current_timezone()) if schedule.copy.get("opened") else None,
        "archives": archives(), "tested": schedule.tested, "tested_at": timezone.datetime.fromtimestamp(schedule.tested["at"], timezone.get_current_timezone()) if schedule.tested else None,
        "latest": installation(settings.BASE_DIR).get("backup"),
        "keep": os.environ.get("MOLNHEIM_DAILY_BACKUP_KEEP", "7"),
    })
