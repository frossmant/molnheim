from django.db import migrations


def forward(apps, schema_editor):
    """The panel's own theme in place of the default it shipped with; another choice stays."""
    apps.get_model("appsettings", "AppSettings").objects.using(schema_editor.connection.alias).filter(
        key="BOOTSTRAP_THEME", value="zephyr").update(value="molnheim-light")


class Migration(migrations.Migration):
    dependencies = [("appsettings", "0034_remove_multiple_owner")]

    operations = [migrations.RunPython(forward, migrations.RunPython.noop)]
