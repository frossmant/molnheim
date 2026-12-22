from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("logs", "0006_instance_name_length")]
    operations = [
        migrations.AddIndex("logs", models.Index(fields=["instance_uuid", "-date", "-id"], name="logs_vm_recent")),
        migrations.AddIndex("logs", models.Index(fields=["-date", "-id"], condition=models.Q(success=False),
                                                  name="logs_recent_failed")),
        migrations.AlterField("logs", "instance_uuid", models.CharField(blank=True, default="", max_length=36,
                                                                        verbose_name="instance UUID")),
    ]
