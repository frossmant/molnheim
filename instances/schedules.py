from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from operations.jobs import submit
from .models import PowerSchedule
from .monitoring import event


def run_schedules():
    now = timezone.now()
    for pk in PowerSchedule.objects.filter(due__lte=now).order_by("due").values_list("pk", flat=True)[:100]:
        with transaction.atomic():
            row = PowerSchedule.objects.select_for_update().filter(pk=pk, due__lte=now).first()
            if not row:
                continue
            vm, owner = row.instance, row.owner
            reason = ""
            if not owner.is_active or not owner.is_superuser or vm.uuid != row.uuid or vm.is_template or vm.compute.read_only:
                reason = "VM or permissions changed"
            elif now - row.due > timedelta(minutes=10):
                reason = "missed execution window"
            else:
                try:
                    with transaction.atomic():
                        submit("instance." + row.action, owner, {"instance": vm.pk},
                               f"schedule-{pk}-{int(row.due.timestamp())}")
                except Exception as exc:
                    reason = type(exc).__name__
            if reason:
                event(vm.name, f"Scheduled {row.action} skipped ({reason})", True)
            if row.daily:
                row.due += timedelta(days=(now - row.due).days + 1)
                row.save(update_fields=["due"])
            else:
                row.delete()
