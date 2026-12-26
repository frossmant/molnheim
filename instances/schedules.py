"""The times a VM is to be started, shut down or restarted at, once or every day."""
from datetime import datetime, timedelta, timezone as clock

from django.db import transaction
from django.utils import timezone

from operations import jobs
from operations.claims import Busy
from vrtManager.util import ConnectionFailed

from .models import PowerSchedule
from .monitoring import event

LATE = timedelta(minutes=10)  # what is later is not done any more
LATE_START = timedelta(hours=12)  # but a start is: else the VM would be off for a day


def following(due, at, now):
    """The first moment after now with that time of the day, in the panel's time zone. One that the clocks skip in spring falls an hour later."""
    zone = timezone.get_default_timezone()
    day = timezone.localtime(max(due, now), zone).date()
    while True:
        moment = datetime.combine(day, at, tzinfo=zone).astimezone(clock.utc)
        if moment > max(due, now):
            return moment
        day += timedelta(days=1)


def _late(row, now):
    """Whether its time is over. A start is made up for, unless the VM was to be shut down since."""
    if row.action != "start":
        return now - row.due > LATE
    return now - row.due > LATE_START or now - row.due > LATE and PowerSchedule.objects.filter(
        instance=row.instance_id, action="shutdown", due__gt=row.due, due__lte=now).exists()


def run_schedules():
    now = timezone.now()
    for pk in PowerSchedule.objects.filter(due__lte=now).order_by("due").values_list("pk", flat=True)[:100]:
        with transaction.atomic():
            row = PowerSchedule.objects.select_for_update().filter(pk=pk, due__lte=now).first()
            if not row:
                continue
            vm, user = row.instance, jobs.standing_in(row.owner)
            reason = ""
            if user is None or vm.uuid != row.uuid or vm.is_template or vm.compute.read_only:
                reason = "VM or permissions changed"
            elif _late(row, now):
                reason = "missed execution window"
            else:
                try:
                    with transaction.atomic():
                        jobs.submit("instance." + row.action, user, {"instance": vm.pk}, f"schedule-{pk}-{int(row.due.timestamp())}", by=jobs.PANEL)
                except (Busy, ConnectionFailed):
                    continue  # at the next pass, until it is too late
                except Exception as exc:
                    reason = type(exc).__name__
            if reason:
                event(vm.name, f"Scheduled {row.action} skipped ({reason})", True)
            if row.daily:
                row.at = row.at or timezone.localtime(row.due, timezone.get_default_timezone()).time()
                row.due = following(row.due, row.at, now)
                row.save(update_fields=["at", "due"])
            else:
                row.delete()
