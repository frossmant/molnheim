import datetime

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("appsettings", "0031_language")]
    operations = [
        migrations.CreateModel(name="PanelBackup", fields=[
            ("id", models.PositiveSmallIntegerField(primary_key=True, serialize=False)),
            ("enabled", models.BooleanField(default=True)),
            ("daily", models.TimeField(default=datetime.time(3, 15))),
            ("requested", models.BooleanField(default=False)),
            ("last_day", models.DateField(null=True)),
            ("status", models.CharField(default="", max_length=12)),
            ("started", models.DateTimeField(null=True)),
        ]),
    ]
