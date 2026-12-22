from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("computes", "0015_last_connected")]
    operations = [
        migrations.AddField("compute", "datacenter", models.CharField(max_length=80, blank=True, null=True, editable=False)),
        migrations.AddField("compute", "customer", models.CharField(max_length=80, blank=True, default="", editable=False)),
        migrations.AddField("compute", "section", models.CharField(max_length=80, blank=True, default="", editable=False)),
    ]
