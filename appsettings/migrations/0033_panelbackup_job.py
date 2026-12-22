from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("appsettings", "0032_panelbackup")]
    operations = [
        migrations.AddField(model_name="panelbackup", name="job_id", field=models.UUIDField(null=True, editable=False)),
    ]
