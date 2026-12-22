from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0016_devices")]
    operations = [
        migrations.AddField("userinstance", "is_power", models.BooleanField(default=True)),
        migrations.AddField("userinstance", "is_console", models.BooleanField(default=True)),
        migrations.AlterModelOptions(
            name="permissionset",
            options={"managed": False, "default_permissions": (), "permissions": (
                ("change_password", "Can change password"),
                ("monitor_hosts", "Read host health and hardware history"),
                ("view_events", "Read system events"),
                ("download_diagnostics", "Download system diagnostics"),
            )},
        ),
    ]
