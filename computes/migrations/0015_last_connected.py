from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("computes", "0014_migration_tls")]
    operations = [
        migrations.AddField(model_name="compute", name="last_connected", field=models.DateTimeField(null=True, blank=True, editable=False)),
    ]
