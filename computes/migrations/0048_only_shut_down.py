from django.db import migrations


def only_off(apps, schema_editor):
    """Hosts are no longer shut down at quiet times, so a group whose VMs moved together for that does nothing."""
    apps.get_model("computes", "PowerGroup").objects.filter(action="move").delete()


class Migration(migrations.Migration):
    dependencies = [("computes", "0047_power_groups"), ("instances", "0056_power_group")]
    operations = [migrations.RunPython(only_off, migrations.RunPython.noop)]
