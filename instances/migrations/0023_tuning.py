from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("instances", "0022_monitoring")]
    operations = [
        migrations.AddField("instance", "tuning_ack", models.JSONField(default=dict, editable=False))
    ]
