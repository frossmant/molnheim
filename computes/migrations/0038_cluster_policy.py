from django.db import migrations, models


def to_capacity(apps, schema_editor):
    """The policy for the VMs with a tag became a setting of each VM."""
    apps.get_model("computes", "Cluster").objects.filter(goal="vital").update(goal="full")


class Migration(migrations.Migration):
    dependencies = [("computes", "0037_cluster_focus")]

    operations = [
        migrations.RunPython(to_capacity, migrations.RunPython.noop),
        migrations.RemoveField(model_name="cluster", name="vital_tags"),
        migrations.AlterField(model_name="cluster", name="goal", field=models.CharField(
            choices=[("full", "Capacity scaling"), ("all", "High availability")], default="full", editable=False, max_length=5)),
    ]
