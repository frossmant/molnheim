from django.db import migrations, models


def pin(apps, schema_editor):
    """Those left out of redundancy were not moved by the panel either, and started again on their host after a crash: now each is said apart."""
    for name in ("Instance", "InstanceTombstone"):
        apps.get_model("instances", name).objects.filter(remote_restart=False, on_crash="").update(on_crash="here")
        apps.get_model("instances", name).objects.filter(remote_restart=False).update(pinned=True)


class Migration(migrations.Migration):
    dependencies = [("instances", "0056_power_group")]
    operations = [
        *(operation for name in ("instance", "instancetombstone") for operation in (
            migrations.AddField(model_name=name, name="redundancy_group", field=models.CharField(blank=True, default="", editable=False, max_length=12)),
            migrations.AddField(model_name=name, name="pinned", field=models.BooleanField(default=False, editable=False)))),
        migrations.RunPython(pin, migrations.RunPython.noop),
    ]
