from django.db import migrations, models


def to_ssh(apps, schema_editor):
    """Hosts reached over TCP (1) or TLS (3) are SSH hosts from now on. Their login was one of libvirt: an administrator sets the SSH user."""
    computes = apps.get_model("computes", "Compute").objects.using(schema_editor.connection.alias)
    computes.filter(type__in=(1, 3)).update(type=2)
    computes.filter(type=2, login="").update(login="root")


class Migration(migrations.Migration):
    dependencies = [("computes", "0032_sealed_passwords")]

    operations = [
        migrations.RunPython(to_ssh, migrations.RunPython.noop),
        migrations.RemoveField(model_name="compute", name="password"),
        migrations.RemoveField(model_name="compute", name="gstfsd_key"),
        migrations.AlterField(model_name="compute", name="type", field=models.IntegerField(default=2, editable=False)),
    ]
