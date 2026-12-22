from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("instances", "0024_samples")]
    operations = [
        migrations.AddField("instance", "vm_group", models.CharField(max_length=80, blank=True, default="", editable=False))
    ]
