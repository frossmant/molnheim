from django.db import migrations, models


def pin(apps, schema_editor):
    """A rule that kept its VMs on their host says so apart now, and that they start again there after a crash."""
    rules = apps.get_model("computes", "RestartRule").objects.filter(restart=False)
    rules.filter(on_crash="").update(on_crash="here")
    rules.update(pinned=True)


class Migration(migrations.Migration):
    dependencies = [("computes", "0049_no_host_saving")]
    operations = [
        migrations.AddField(model_name="restartrule", name="pinned", field=models.BooleanField(default=False)),
        migrations.RunPython(pin, migrations.RunPython.noop),
    ]
