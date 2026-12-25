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
    setting.objects.using(alias).get_or_create(key="HEARTBEAT_URL", defaults={
        "name": _("Address to call"), "value": "", "choices": "", "description": _("Called about every five minutes. The monitor there tells you when the calls stop")})


def remove(apps, schema_editor):
    apps.get_model("appsettings", "AppSettings").objects.using(schema_editor.connection.alias).filter(key="HEARTBEAT_URL").delete()


class Migration(migrations.Migration):
    dependencies = [("appsettings", "0043_mail_relay")]

    operations = [migrations.RunPython(add, remove)]
