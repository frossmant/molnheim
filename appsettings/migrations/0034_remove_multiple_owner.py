from django.db import migrations


def remove(apps, schema_editor):
    """A VM can always be given to more than one user."""
    apps.get_model("appsettings", "AppSettings").objects.using(schema_editor.connection.alias).filter(
        key="ALLOW_INSTANCE_MULTIPLE_OWNER").delete()


class Migration(migrations.Migration):
    dependencies = [("appsettings", "0033_panelbackup_job")]
    operations = [migrations.RunPython(remove, migrations.RunPython.noop)]
