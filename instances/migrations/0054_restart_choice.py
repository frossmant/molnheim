from django.db import migrations, models


def to_policy(apps, schema_editor):
    """Off meant: nothing asked for. Now that is the cluster's policy, and off is a VM that stays on its host."""
    for name in ("Instance", "InstanceTombstone"):
        apps.get_model("instances", name).objects.filter(remote_restart=False).update(remote_restart=None)


def to_off(apps, schema_editor):
    for name in ("Instance", "InstanceTombstone"):
        apps.get_model("instances", name).objects.filter(remote_restart=None).update(remote_restart=False)


class Migration(migrations.Migration):
    dependencies = [("instances", "0053_restart_copy")]

    operations = [
        migrations.AlterField("instance", "remote_restart", models.BooleanField(editable=False, null=True)),
        migrations.AlterField("instancetombstone", "remote_restart", models.BooleanField(editable=False, null=True)),
        migrations.RunPython(to_policy, to_off),
    ]
