import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def to_groups(apps, schema_editor):
    """The one quiet time of a cluster is that of a group with all its VMs."""
    Group = apps.get_model("computes", "PowerGroup")
    rows = apps.get_model("computes", "PowerSaving").objects
    for row in rows.all():
        if row.enabled or row.asleep or (row.starts, row.ends, row.weekdays) != ("22:00", "06:00", "0123456"):
            Group.objects.create(cluster_id=row.cluster_id, name="All VMs", action="move", everyone=True, enabled=row.enabled, owner_id=row.owner_id,
                                 starts=row.starts, ends=row.ends, weekdays=row.weekdays)
    rows.update(enabled=True)  # whether an empty host is shut down: the group has whether there is a quiet time


class Migration(migrations.Migration):
    dependencies = [("computes", "0046_redundant_vms"), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(
            name="PowerGroup",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=40)),
                ("action", models.CharField(choices=[("move", "Move together"), ("off", "Shut down")], default="move", max_length=4)),
                ("enabled", models.BooleanField(default=True)),
                ("starts", models.CharField(default="22:00", max_length=5)),
                ("ends", models.CharField(default="06:00", max_length=5)),
                ("weekdays", models.CharField(default="0123456", max_length=7)),
                ("everyone", models.BooleanField(default=False)),
                ("removed", models.BooleanField(default=False, editable=False)),
                ("resting", models.JSONField(default=dict, editable=False)),
                ("cluster", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="power_groups", to="computes.cluster")),
                ("owner", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["name", "pk"]},
        ),
        migrations.AddConstraint(model_name="powergroup", constraint=models.UniqueConstraint(
            condition=models.Q(("removed", False)), fields=("cluster", "name"), name="one_power_group_name")),
        migrations.RunPython(to_groups, migrations.RunPython.noop),
        *(migrations.RemoveField(model_name="powersaving", name=name) for name in ("starts", "ends", "weekdays")),
        migrations.AlterField(model_name="powersaving", name="enabled", field=models.BooleanField(default=True)),
    ]
