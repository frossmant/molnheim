"""Power saving groups are gone. What one has shut down is started again: at the end of its quiet time, a quarter of an hour from now at the earliest."""
from datetime import datetime, timedelta

from django.conf import settings
from django.db import migrations
from django.utils import timezone


def start(apps, schema_editor):
    Instance, PowerSchedule = apps.get_model("instances", "Instance"), apps.get_model("instances", "PowerSchedule")
    first = apps.get_model(settings.AUTH_USER_MODEL).objects.filter(is_superuser=True, is_active=True).order_by("pk").first()
    soon = timezone.now() + timedelta(minutes=15)
    for group in apps.get_model("computes", "PowerGroup").objects.exclude(resting={}).select_related("owner"):
        owner = group.owner if group.owner and group.owner.is_active and group.owner.is_superuser else first
        try:
            due = max(soon, datetime.fromisoformat(group.resting.get("until", "")))
        except ValueError:
            due = soon
        for uuid in group.resting.get("vms", {}):
            for vm in Instance.objects.filter(uuid=uuid, is_template=False)[:1]:
                if owner:
                    PowerSchedule.objects.create(instance=vm, owner=owner, action="start", due=due, uuid=uuid)


class Migration(migrations.Migration):

    dependencies = [
        ("instances", "0058_chosen_vms"),
        ("computes", "0051_chosen_vms"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [migrations.RunPython(start, migrations.RunPython.noop)]
