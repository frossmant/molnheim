import os

from django.db import migrations, models

SSH = 2  # vrtManager.connection.CONN_SSH


def from_environment(apps, schema_editor):
    """The hosts MOLNHEIM_HARDWARE_HOSTS names, each with a switch of its own from here on."""
    names = {name.strip() for name in os.getenv("MOLNHEIM_HARDWARE_HOSTS", "").split(",") if name.strip()}
    hosts = apps.get_model("computes", "Compute").objects.using(schema_editor.connection.alias).filter(type=SSH)
    (hosts if "*" in names else hosts.filter(name__in=names)).update(watch_hardware=True)


class Migration(migrations.Migration):
    dependencies = [("computes", "0027_unwritten_data_limit")]

    operations = [
        migrations.AddField(
            model_name="compute", name="watch_hardware",
            field=models.BooleanField(
                default=False, verbose_name="read its hardware over SSH",
                help_text="Temperatures, fans, disks and power supplies, its limit for unwritten data, and the live statistics. "
                          "Only for SSH hosts. The panel runs fixed commands that read, and changes nothing")),
        migrations.RunPython(from_environment, migrations.RunPython.noop),
    ]
