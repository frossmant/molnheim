from django.core.management.color import no_style
from django.db import migrations
from django.utils.translation import gettext_noop as _

ROWS = [
    ("TWO_FACTOR", _("Two-factor sign-in"), "True", "True,False", _("Users can set up an authenticator app on their profile and are asked for its code")),
    ("TWO_FACTOR_REQUIRED", _("Who must set it up"), "nobody", "nobody,administrators,everyone", _("They set it up at their next page. A role can ask it of its users too")),
    ("PASSKEYS", _("Passkeys"), "True", "True,False", _("Users can add a passkey on their profile and sign in with it")),
    ("BROWSER_NOTIFICATIONS", _("Browser notifications"), "True", "True,False", _("Users can turn on notifications in their browser or on their phone")),
    ("SERIAL_CONSOLE", _("Serial console"), "False", "True,False", _("For VMs without graphics: a text console in the browser")),
]


def add(apps, schema_editor):
    setting = apps.get_model("appsettings", "AppSettings")
    alias = schema_editor.connection.alias
    # see 0014: move a PostgreSQL id sequence past the fixed ids first
    with schema_editor.connection.cursor() as cursor:
        for sql in schema_editor.connection.ops.sequence_reset_sql(no_style(), [setting]):
            cursor.execute(sql)
    for key, name, value, choices, description in ROWS:
        setting.objects.using(alias).get_or_create(key=key, defaults={"name": name, "value": value, "choices": choices, "description": description})


def remove(apps, schema_editor):
    apps.get_model("appsettings", "AppSettings").objects.using(schema_editor.connection.alias).filter(key__in=[row[0] for row in ROWS]).delete()


class Migration(migrations.Migration):
    dependencies = [("appsettings", "0041_wastebasket")]

    operations = [migrations.RunPython(add, remove)]
