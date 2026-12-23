from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("computes", "0023_default_identity")]
    operations = [
        migrations.AddField("cluster", "automation", models.JSONField(default=dict, editable=False)),
    ]
