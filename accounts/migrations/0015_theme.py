from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0014_backup_quota")]
    operations = [
        migrations.AddField(model_name="userattributes", name="theme", field=models.CharField(max_length=64, blank=True, default="", editable=False)),
    ]
