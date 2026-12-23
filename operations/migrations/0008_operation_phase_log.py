from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("operations", "0007_operation_recent_end")]
    operations = [
        migrations.AddField("operation", "phase_log", models.JSONField(default=list, editable=False)),
    ]
