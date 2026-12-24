import os

from django.core.management.color import no_style
from django.db import migrations
from django.utils.translation import gettext_noop as _

SETTINGS = (
    (_("CPU (%)"), "HOST_CPU_LIMIT", "CPU", 90, _("In use above this, for the host's alarm and the notifications")),
    (_("Memory (%)"), "HOST_MEMORY_LIMIT", "MEMORY", 90, _("In use above this")),
    (_("Storage pool (%)"), "HOST_STORAGE_LIMIT", "STORAGE", 85, _("Used of the fullest pool above this")),
)


def change_settings(apps, schema_editor):
    """The limits from the environment become settings; the alert channels are notification targets now (operations 0011)."""
    setting = apps.get_model("appsettings", "AppSettings")
    db_alias = schema_editor.connection.alias
    # see 0014: move a PostgreSQL id sequence past the fixed ids first
    with schema_editor.connection.cursor() as cursor:
        for sql in schema_editor.connection.ops.sequence_reset_sql(no_style(), [setting]):
            cursor.execute(sql)
    for name, key, variable, usual, description in SETTINGS:
        value = os.getenv(f"MOLNHEIM_{variable}_THRESHOLD", "")
        value = value if value.isdecimal() and 1 <= int(value) <= 100 else str(usual)
        setting.objects.using(db_alias).get_or_create(key=key, defaults={"name": name, "value": value, "choices": "", "description": description})
    setting.objects.using(db_alias).filter(key__in=("ALERT_EMAILS", "ALERT_WEBHOOK")).delete()


def del_settings(apps, schema_editor):
    apps.get_model("appsettings", "AppSettings").objects.using(schema_editor.connection.alias).filter(
        key__in=[key for _name, key, *_rest in SETTINGS]).delete()


class Migration(migrations.Migration):
    dependencies = [("appsettings", "0035_molnheim_theme"), ("operations", "0011_former_alert_channels")]

    operations = [migrations.RunPython(change_settings, del_settings)]
