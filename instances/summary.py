"""The week in a few lines, to the notification targets that want it (operations.events, panel.summary): on Monday morning."""
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext_noop as _

from operations import alerts
from operations.models import Operation
from operations.utils import say

from . import attention, forecast
from .models import HostAlarm, SentSummary

HOUR = 7  # on Mondays, in the panel's time zone
NAMED = 5  # of a list


def _names(names):
    names = list(names)
    return ", ".join(names[:NAMED]) + (f" (+{len(names) - NAMED})" if len(names) > NAMED else "")


def lines(now):
    """(the number of findings, the summary's messages, a line each)"""
    from molnheim.common_tags import binary_size

    since, found = now - timedelta(days=7), attention.found()
    ended = Operation.objects.filter(finished_at__gte=since)
    backups = ended.filter(kind="backup.create")
    rows = [say(_("Backups: %(done)s taken, %(failed)s failed"), done=backups.filter(state=Operation.SUCCEEDED).count(),
                failed=backups.filter(state=Operation.FAILED).count())]
    if found["unprotected"]:
        rows.append(say(_("VMs without a current backup: %(names)s"), names=_names(row.vm.name for row in found["unprotected"])))
    for pool in found["filling"][:NAMED]:
        rows.append(say(_("Storage pool %(name)s: %(percent)s%% used, full in %(days)s days at this pace"), name=pool["name"],
                        percent=pool["percent"], days=pool["left"]))
    if grown := forecast.growth(limit=3):
        rows.append(say(_("Grew the most in a month: %(names)s"), names=", ".join(f"{vm.name} +{binary_size(vm.more)}" for vm in grown)))
    missing = [state for state in found["patches"] if state.security]
    if missing:
        rows.append(say(_("Security patches are missing on: %(names)s"), names=_names((state.instance or state.compute).name for state in missing)))
    alarms = HostAlarm.objects.filter(opened_at__gte=since)
    if alarms:
        rows.append(say(_("Host alarms: %(count)s, on %(names)s"), count=len(alarms), names=_names(sorted({alarm.compute.name for alarm in alarms.select_related("compute")}))))
    if failed := ended.filter(state=Operation.FAILED).exclude(kind="backup.create").count():
        rows.append(say(_("Other failed jobs: %(count)s"), count=failed))
    count = sum(len(part) if isinstance(part, list) else part.count() for part in found.values())
    rows.append(say(_("Needs attention now: %(count)s"), count=count))
    return count, [message for row in rows for message in row]


def run():
    now = timezone.localtime()
    if now.weekday() or now.hour < HOUR or not alerts.wanted("panel.summary"):
        return
    try:
        with transaction.atomic():
            SentSummary.objects.create(day=now.date())
    except IntegrityError:
        return  # sent this morning
    SentSummary.objects.filter(day__lt=now.date() - timedelta(days=60)).delete()
    count, text = lines(now)
    subject = say(_("The week in Molnheim: %(count)s need attention"), count=count) if count else say(_("The week in Molnheim: all is well"))
    alerts.alert(subject, text, event="panel.summary", path="/attention/")
