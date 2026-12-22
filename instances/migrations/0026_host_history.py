from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("instances", "0025_vm_group")]
    operations = [
        migrations.AddField("hostsample", "archived", models.BooleanField(default=False)),
        migrations.AddIndex("hostsample", models.Index(fields=["archived", "at"], name="host_sample_retention")),
    ]
