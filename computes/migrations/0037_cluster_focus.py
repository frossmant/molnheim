from django.db import migrations, models


def to_capacity(apps, schema_editor):
    """Capacity is what a cluster is for unless said otherwise: those that never chose had the earlier default."""
    apps.get_model("computes", "Cluster").objects.filter(goal="all").update(goal="full")


class Migration(migrations.Migration):
    dependencies = [("computes", "0036_cluster_goal")]

    operations = [
        migrations.AlterField(model_name="cluster", name="goal", field=models.CharField(
            choices=[("full", "Capacity"), ("all", "High availability"), ("vital", "Redundancy")], default="full", editable=False, max_length=5)),
        migrations.RunPython(to_capacity, migrations.RunPython.noop),
    ]
