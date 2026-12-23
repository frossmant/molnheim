import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("instances", "0033_config_differs")]
    operations = [
        migrations.CreateModel(
            name="SavedConfig",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("xml", models.TextField(editable=False)),
                ("digest", models.CharField(editable=False, max_length=64)),
                ("cause", models.CharField(blank=True, default="", editable=False, max_length=255)),
                ("username", models.CharField(blank=True, default="", editable=False, max_length=150)),
                ("instance", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="saved_configs",
                                               to="instances.instance")),
            ],
            options={"ordering": ["-pk"]},
        ),
    ]
