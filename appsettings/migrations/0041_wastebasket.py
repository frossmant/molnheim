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
    setting.objects.using(alias).get_or_create(key="WASTEBASKET_DAYS", defaults={
        "name": _("Keep deleted VMs (days)"), "value": "7", "choices": "",
        "description": _("How long a deleted VM can be put back, with its disks (0: it is deleted at once)")})


def remove(apps, schema_editor):
    apps.get_model("appsettings", "AppSettings").objects.using(schema_editor.connection.alias).filter(key="WASTEBASKET_DAYS").delete()


class Migration(migrations.Migration):
    dependencies = [("appsettings", "0040_plain_names")]

    operations = [migrations.RunPython(add, remove)]
