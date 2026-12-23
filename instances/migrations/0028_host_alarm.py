from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("instances", "0027_cluster_flavors"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name="HostAlarm",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("condition", models.CharField(max_length=80)),
                ("detail", models.CharField(max_length=255)),
                ("opened_at", models.DateTimeField(auto_now_add=True)),
                ("observed_at", models.DateTimeField()),
                ("acknowledged_at", models.DateTimeField(null=True)),
                ("resolved_at", models.DateTimeField(db_index=True, null=True)),
                ("acknowledged_by", models.ForeignKey(null=True, on_delete=models.SET_NULL, to=settings.AUTH_USER_MODEL)),
                ("compute", models.ForeignKey(on_delete=models.CASCADE, to="computes.compute")),
            ],
            options={"constraints": [models.UniqueConstraint(
                condition=models.Q(resolved_at__isnull=True), fields=("compute", "condition"),
                name="open_alarm_per_condition")]},
        ),
    ]
