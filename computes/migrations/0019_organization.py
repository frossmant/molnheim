from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("computes", "0018_cluster")]
    operations = [
        migrations.CreateModel(name="Organization", fields=[
            ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("site", models.CharField(max_length=80)),
            ("name", models.CharField(max_length=80)),
        ], options={"constraints": [models.UniqueConstraint(fields=("site", "name"), name="unique_site_organization")]}),
    ]
