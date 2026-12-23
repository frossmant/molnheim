from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("instances", "0028_host_alarm")]
    operations = [
        migrations.AddField("instance", "disk_warning", models.TextField(blank=True, default="")),
    ]
