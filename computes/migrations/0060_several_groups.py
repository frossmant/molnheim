from django.db import migrations, models


def fill(apps, _schema):
    Compute = apps.get_model("computes", "Compute")
    for pk, name in Compute.objects.exclude(host_group="").values_list("pk", "host_group"):
        Compute.objects.filter(pk=pk).update(host_groups=[name])


class Migration(migrations.Migration):

    dependencies = [
        ("computes", "0059_host_drills"),
    ]

    operations = [
        migrations.AddField(model_name="compute", name="host_groups", field=models.JSONField(default=list, editable=False)),
        migrations.AddField(model_name="restartrule", name="group", field=models.CharField(blank=True, default="", editable=False, max_length=12)),
        migrations.RunPython(fill, migrations.RunPython.noop),
    ]
