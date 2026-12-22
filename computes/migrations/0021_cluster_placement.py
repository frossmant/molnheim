from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("computes", "0020_inventory")]
    operations = [
        migrations.AddField(
            model_name="cluster", name="placement_rule",
            field=models.CharField(max_length=12, default="balanced", editable=False,
                                   choices=[("balanced", "Balanced"), ("memory", "Most free memory"),
                                            ("cpu", "Most free CPUs"), ("manual", "Manual")]),
        ),
    ]
