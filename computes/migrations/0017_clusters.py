from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("computes", "0016_placement")]
    operations = [
        migrations.RenameField("compute", "section", "cluster"),
        migrations.AddField("compute", "iso_pool", models.CharField(max_length=255, default="iso", editable=False)),
        migrations.CreateModel(name="Datacenter", fields=[
            ("name", models.CharField(max_length=80, primary_key=True, serialize=False)),
        ]),
    ]
