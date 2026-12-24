from django.core.management.color import no_style
from django.db import migrations
from django.utils.translation import gettext_noop as _


def add(apps, schema_editor):
    setting = apps.get_model("appsettings", "AppSettings")
    alias = schema_editor.connection.alias
    # see 0014: move a PostgreSQL id sequence past the fixed ids first
    with schema_editor.connection.cursor() as cursor:
        for sql in schema_editor.connection.ops.sequence_reset_sql(no_style(), [setting]):
            cursor.execute(sql)
    setting.objects.using(alias).get_or_create(key="SETUP_CHECKLIST", defaults={
        "name": _("Setup checklist"), "value": "True", "choices": "True,False",
        "description": _("What the installation still lacks, on the administrators' dashboard until all of it is done")})


def remove(apps, schema_editor):
    apps.get_model("appsettings", "AppSettings").objects.using(schema_editor.connection.alias).filter(key="SETUP_CHECKLIST").delete()


class Migration(migrations.Migration):
    dependencies = [("appsettings", "0036_monitoring_limits")]

    operations = [migrations.RunPython(add, remove)]
