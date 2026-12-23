from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("storages", "0002_remove_api_only_models"), ("computes", "0023_default_identity"),
                    ("vmbackups", "0012_target_pool_name")]
    operations = [
        migrations.CreateModel(
            name="ClusterStorage",
            fields=[
                ("cluster", models.OneToOneField(on_delete=models.CASCADE, primary_key=True, serialize=False,
                                                to="computes.cluster")),
                ("media", models.CharField(blank=True, max_length=255)),
                ("backup", models.ForeignKey(null=True, on_delete=models.PROTECT, to="vmbackups.backuptarget")),
            ],
        ),
        migrations.CreateModel(
            name="PoolSharing",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("name", models.CharField(max_length=255)),
                ("mode", models.CharField(default="auto", max_length=12)),
                ("evidence", models.JSONField(default=dict)),
                ("checked", models.DateTimeField(null=True)),
                ("cluster", models.ForeignKey(on_delete=models.CASCADE, to="computes.cluster")),
            ],
            options={"unique_together": {("cluster", "name")}},
        ),
    ]
