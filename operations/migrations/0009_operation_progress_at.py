from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("operations", "0008_operation_phase_log")]
    operations = [
        migrations.AddField("operation", "progress_at", models.DateTimeField(null=True, editable=False)),
    ]
