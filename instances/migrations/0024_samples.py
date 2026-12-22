from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("instances", "0023_tuning")]
    operations = [
        migrations.AddField("instance", "tuning_samples", models.JSONField(default=list, editable=False))
    ]
