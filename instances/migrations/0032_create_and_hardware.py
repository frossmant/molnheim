from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("instances", "0031_tombstone_groups")]
    operations = [
        migrations.AlterModelOptions(
            name="permissionset",
            options={"default_permissions": (), "managed": False, "permissions": [
                ("clone_instances", "Can clone instances"),
                ("passwordless_console", "Can access console without password"),
                ("view_instances", "Can view instances"),
                ("snapshot_instances", "Can snapshot instances"),
                ("backup_instances", "Can back up instances"),
                ("details_instances", "Can see instance details and statistics"),
                ("power_instances", "Can start and stop instances"),
                ("console_instances", "Can open instance consoles"),
                ("media_instances", "Can mount ISO images"),
                ("change_instances", "Can edit instance settings and resources"),
                ("console_settings", "Can change console settings"),
                ("delete_instances", "Can delete instances"),
                ("edit_templates", "Can edit templates"),
                ("hardware_instances", "Can add and remove disks and network cards"),
                ("create_instances", "Can create instances"),
            ]},
        ),
    ]
